"""Todo write contract, session recovery, and read-only historical data."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from box_agent.agent import Agent
from box_agent.config import ToolsConfig
from box_agent.session_history import revise_agent_history, revision_request
from box_agent.session_log import SessionLog
from box_agent.tools.todo_tool import TodoReadTool, TodoReview, TodoStore, TodoWriteTool


@pytest.fixture
def tools():
    store = TodoStore()
    return SimpleNamespace(store=store, write=TodoWriteTool(store), read=TodoReadTool(store))


async def create(tools, *states):
    rows = [{"task": f"Task {idx}", "status": s} for idx, s in enumerate(states)]
    return await tools.write.invoke({"action": "create", "todos": rows})


async def update(tools, *changes):
    return await tools.write.invoke({"action": "update", "todos": list(changes)})


@pytest.mark.parametrize("states,expected", [
    (["pending"], False), (["completed", "pending"], False), (["in_progress", "pending"], True),
])
async def test_handoff_guidance_is_model_only_and_scoped_to_new_open_items(tools, states, expected):
    hint = "before that action"
    result = await create(tools, *states)
    assert result.success and (hint in result.model_context) is expected
    assert hint not in result.content and hint not in str(result.raw_output)
    assert hint not in (await update(tools, {"id": str(len(states)), "status": "in_progress"})).model_context


async def test_progress_requires_the_written_version_and_consumes_each_check_once(tmp_path, tools):
    from box_agent.tools.file_tools import ReadTool, WriteTool

    review = TodoReview(tools.write)
    await create(tools, "in_progress", "pending", "pending")
    writer, reader = WriteTool(str(tmp_path)), ReadTool(str(tmp_path))
    path = tmp_path / "schedule.ics"

    async def write_and_check(step, content, *, replace=False):
        written = await writer.invoke({"path": path.name, "content": content})
        assert written.success
        review.observe(writer.name, written, step)
        if replace:
            path.write_text("different version")
        read = await reader.invoke({"path": path.name, "refresh": True})
        assert read.success
        review.observe(reader.name, read, step)
        return review.reminder(progress_step=step)

    assert not await write_and_check(1, "first", replace=True)
    assert await write_and_check(2, "second")
    assert not await write_and_check(3, "third")
    await update(tools, {"id": "1", "status": "completed"}, {"id": "2", "status": "in_progress"})
    review.observe(reader.name, await reader.invoke({"path": path.name}), 4)
    assert not review.reminder(progress_step=4)
    assert await write_and_check(5, "fourth")


async def test_create_with_conflicting_ids_explains_how_to_recover_without_reading_or_mutating(tools):
    invalid = await tools.write.invoke({"action": "create", "todos": [
        {"id": "1", "task": "Check HTML", "status": "in_progress"},
        {"id": "9", "task": "Publish", "status": "pending"},
    ]})
    assert not invalid.success
    assert "Omit id" in invalid.error and "todo_read" not in invalid.error
    assert not tools.store.list()
    assert (await create(tools, "in_progress", "pending")).success


def test_todo_contract_has_no_policy_switch(tools):
    assert {"enable_plan", "todo_active_policy"}.isdisjoint(ToolsConfig.model_fields)
    params = tools.write.to_schema()["input_schema"]
    assert params == tools.write.to_openai_schema()["function"]["parameters"]
    assert set(params["properties"]) == {"action", "todos"}
    assert params["required"] == ["action", "todos"]
    assert "Omit on create" in params["properties"]["todos"]["items"]["properties"]["id"]["description"]
    description = tools.write.description
    assert "plan_write" not in description
    assert "user-visible task list" in description
    assert "Use 'create' to append tasks and 'update' to modify existing tasks by ID" in description
    assert "On create, supply task and status but omit id" in description
    assert "in_progress before starting it and completed once verified" in description
    assert "Tasks running concurrently can all be in_progress" in description
    assert "Provide a reason for blocked or cancelled tasks" in description
    assert "Only call this tool when the list changes" in description
    assert "recover task details or IDs" in tools.read.description
    properties = tools.write.parameters["properties"]
    assert properties["action"]["enum"] == ["create", "update"]
    assert properties["todos"]["items"]["properties"]["status"]["description"] == "Required for create."


@pytest.mark.parametrize("item", [
    {"id": "9", "task": "Check inputs", "status": "pending"},
    {"task": "Check inputs"},
])
async def test_create_format_error_gives_a_working_example_without_reading_todos(tools, item):
    assert (await create(tools, "in_progress")).success
    before = tools.store.list()
    result = await tools.write.invoke({"action": "create", "todos": [item]})
    assert not result.success and tools.store.list() == before
    assert "todo_read" not in result.error
    example = json.loads(result.error[result.error.index("{"):])
    assert example["action"] == "create" and all("id" not in row for row in example["todos"])
    assert (await tools.write.invoke(example)).success
    assert tools.store.get("1") == before[0] and tools.store.get("2") is not None


async def test_first_zero_and_zero_during_handoff(tools):
    reminder = "No task is in_progress. Mark the next task in_progress when you start it."
    initial = await create(tools, "pending", "pending")
    assert initial.success and reminder not in initial.model_context
    assert initial.raw_output["summary"]["in_progress"] == 0
    assert (await update(tools, {"id": "1", "status": "in_progress"})).success
    complete = {"id": "1", "status": "completed"}
    activate = {"id": "2", "status": "in_progress"}
    result = await update(tools, complete)
    assert result.success and tools.store.get("2")["status"] == "pending"
    assert reminder not in result.model_context
    assert (await update(tools, activate)).success
    final = await update(tools, {"id": "2", "status": "completed"})
    assert final.success and final.raw_output["summary"]["completed"] == 2
    assert reminder not in final.model_context


async def test_parallel_tasks_can_start_together_and_finish_independently(tools):
    result = await create(tools, "in_progress", "in_progress", "in_progress")
    assert result.success and result.raw_output["summary"]["in_progress"] == 3
    done = await update(tools, {"id": "2", "status": "completed"})
    assert done.success and done.raw_output["summary"]["in_progress"] == 2
    active = await tools.read.invoke({"status": "in_progress"})
    assert active.success and "#1 " in active.content and "#3 " in active.content
    assert "#2 " not in active.content


async def test_invalid_batch_is_atomic_and_followup_still_works(tools):
    invalid = await create(tools, "in_progress", "in_progress", "blocked")
    assert not invalid.success and "reason" in invalid.error
    assert tools.store.list() == []
    assert (await create(tools, "in_progress", "pending")).success
    before = tools.store.list()
    bad = await update(tools, {"id": "1", "task": "New name"}, {"id": "2", "status": "blocked"})
    assert not bad.success and tools.store.list() == before
    ok = await update(tools, {"id": "2", "status": "in_progress"}, {"id": "1", "task": "New name"})
    assert ok.success and ok.raw_output["summary"]["in_progress"] == 2
    more = await tools.write.invoke({"action": "create", "todos": [{"task": "More", "status": "pending"}]})
    assert more.success and more.raw_output["items"][-1]["id"] == "3"


async def test_blocked_cancelled_resume_and_read(tools):
    assert (await create(tools, "in_progress", "pending")).success
    result = await update(tools, {"id": "1", "status": "blocked", "reason": "Need file"},
                          {"id": "2", "status": "cancelled", "reason": "Out of scope"})
    assert result.success
    assert result.raw_output["summary"] == dict(total=2, completed=0, pending=0, in_progress=0,
                                                blocked=1, cancelled=1)
    assert "Need file" in (await tools.read.invoke({"status": "blocked"})).content
    assert "Out of scope" in tools.read.compaction_state()[1]
    pending = await update(tools, {"id": "1", "status": "pending"})
    assert pending.success
    assert (await update(tools, {"id": "1", "status": "in_progress"})).success
    assert "reason" not in tools.store.get("1")
    assert not (await update(tools, {"id": "2", "status": "pending"})).success


@pytest.mark.parametrize("action,changes", [
    ("set", [{"task": "Invalid", "status": "pending"}]),
    ("transition", [{"id": "1", "status": "completed"}]),
    ("create", [{"task": "Task 0", "status": "pending"}]),
    ("create", [{"task": "New"}]),
    ("create", [{"id": "9", "task": "New", "status": "pending"}]),
    ("create", [{"task": " ", "status": "pending"}]),
    ("update", []),
    ("update", [{"status": "pending"}]),
    ("update", [{"id": "1"}]),
    ("update", [{"id": "1", "status": "blocked"}]),
    ("update", [{"id": "1", "status": "cancelled", "reason": " "}]),
    ("update", [{"id": "1", "status": "bad"}]),
    ("update", [{"id": "1", "task": "New"}, {"id": "99", "status": "pending"}]),
    ("update", [{"id": "1", "task": "New"}, {"id": "1", "status": "completed"}]),
])
async def test_bad_batch_does_not_mutate(tools, action, changes):
    assert (await create(tools, "in_progress")).success
    before = tools.store.list()
    result = await tools.write.invoke({"action": action, "todos": changes})
    assert not result.success and tools.store.list() == before


async def test_legacy_planning_labels_do_not_change_todo_identity_or_requirements(tools):
    params = tools.write.parameters["properties"]["todos"]["items"]["properties"]
    assert "source" not in params
    old = {"id": "chart", "task": "Chart", "status": "pending", "source": "optional"}
    result = await tools.write.invoke({"action": "create", "todos": [old]})
    assert result.success and "source" not in result.raw_output["items"][0]
    assert "optional" not in result.model_context
    assert old["source"] == "optional"
    result = await update(tools, {"id": "chart", "source": "user", "status": "in_progress"})
    assert result.success and tools.store.get("#1")["status"] == "in_progress"
    assert "source" not in tools.store.get("chart")
    restored = TodoStore()
    restored.restore([{**tools.store.get("1"), "source": "optional"}])
    assert restored.get("chart")["id"] == "1"
    assert "optional" not in TodoReadTool(restored).compaction_state()[1]


async def test_log_roundtrip_and_no_spurious_writes(tools, tmp_path):
    root = tmp_path / "logs"
    log = SessionLog.create(root, session_id="policy", cwd=tmp_path)
    try:
        tools.write.configure_session_persistence(log, [])
        assert (await create(tools, "in_progress", "pending")).success
        assert (await update(tools, {"id": "1", "status": "in_progress"})).success
        assert not (await update(tools, {"id": "2", "status": "blocked"})).success
        assert (await update(tools, {"id": "2", "status": "in_progress"})).success
        assert log.path.read_text().count('"todo/write"') == 2
    finally:
        log.close()
    reopened = SessionLog.open(root, session_id="policy", cwd=tmp_path)
    try:
        restored = TodoStore()
        TodoWriteTool(restored).configure_session_persistence(reopened, reopened.replay().todos)
        assert len(restored.list("in_progress")) == 2
        assert restored.list() == tools.store.list()
    finally:
        reopened.close()


async def test_rewind_to_unreadable_snapshot_does_not_revive_discarded_tasks(tools, tmp_path):
    log = SessionLog.create(tmp_path, session_id="rewind", cwd=tmp_path)
    try:
        incomplete = [{"id": "99", "task": "old", "status": "pending"}]
        log.append("todo/write", {"todos": incomplete})
        log.append("turn/binding", {"turn_id": "target"})
        log.flush()
        agent = Agent(
            llm_client=SimpleNamespace(model="test", max_output_tokens=500),
            system_prompt="system", tools=[tools.write, tools.read], workspace_dir=str(tmp_path),
            deferred_mcp_loading_enabled=False, session_log=log,
        )
        assert (await create(tools, "in_progress")).success
        revision = revision_request(
            log.events, target_turn_id="target", turn_id="rewound",
            expected_revision_id="initial", fingerprint="edit",
        )
        await revise_agent_history(agent, revision)
        assert log.replay().todos == incomplete
        assert tools.store.list() == []
        assert (await tools.write.invoke({
            "action": "create", "todos": [{"task": "replacement", "status": "pending"}],
        })).success
        assert [item["task"] for item in log.replay().todos] == ["replacement"]
    finally:
        log.close()


async def test_concurrent_starts_commit_both_active_items(tools, tmp_path):
    log = SessionLog.create(tmp_path, session_id="concurrent", cwd=tmp_path)
    try:
        tools.write.configure_session_persistence(log, [])
        assert (await create(tools, "pending", "pending")).success
        results = await asyncio.gather(
            update(tools, {"id": "1", "status": "in_progress"}),
            update(tools, {"id": "2", "status": "in_progress"}),
        )
        assert all(result.success for result in results)
        assert [row["id"] for row in tools.store.list("in_progress")] == ["1", "2"]
        assert log.replay().todos == tools.store.list()
        assert [event["type"] for event in log.events].count("todo/write") == 3
    finally:
        log.close()


async def test_failed_save_does_not_publish_new_state(tools):
    assert (await create(tools, "in_progress", "pending")).success
    before = tools.store.list()

    def unavailable(_candidate):
        raise OSError("test sink unavailable")

    tools.store.set_change_sink(unavailable)
    patch = ({"id": "1", "status": "completed"}, {"id": "2", "status": "in_progress"})
    with pytest.raises(OSError, match="test sink unavailable"):
        await update(tools, *patch)
    assert tools.store.list() == before
    assert (await tools.read.invoke({})).success


async def test_no_active_when_last_available_task_blocks(tools):
    assert (await create(tools, "in_progress", "pending")).success
    block = {"id": "1", "status": "blocked", "reason": "Missing input"}
    result = await update(tools, block)
    assert result.success and result.raw_output["summary"]["in_progress"] == 0
    result = await update(tools, block, {"id": "2", "status": "blocked", "reason": "Dependency"})
    assert result.success and result.raw_output["summary"]["blocked"] == 2
    assert result.raw_output["summary"]["in_progress"] == 0
    assert "Missing input" in result.model_context and "Dependency" in result.model_context
    assert "Mark the next task" not in result.model_context


def _persisted_item(
    todo_id: str,
    *,
    status: str,
    priority: str = "medium",
) -> dict:
    return {
        "id": todo_id,
        "task": f"Task {todo_id}",
        "status": status,
        "priority": priority,
        "created_at": "2026-08-10T00:00:00",
    }


@pytest.mark.asyncio
async def test_historical_log_reopens_without_rewriting_or_auto_start(tmp_path):
    root = tmp_path / "logs"
    items = [_persisted_item("2", status="completed"), _persisted_item("7", status="pending", priority="high")]
    log = SessionLog.create(root, session_id="older", cwd=tmp_path)
    try:
        log.append("todo/write", {"todos": items})
    finally:
        log.close()
    reopened = SessionLog.open(root, session_id="older", cwd=tmp_path)
    try:
        store = TodoStore()
        writer = TodoWriteTool(store)
        writer.configure_session_persistence(reopened, reopened.replay().todos)
        reader = TodoReadTool(store)
        assert store.list() == items
        assert "[high]" in (await reader.invoke({"todo_id": "7"})).content
        assert "○ #7" in reader.compaction_state()[1]
        assert reopened.path.read_text().count('"todo/write"') == 1
        assert (await writer.invoke({"action": "update", "todos": [{"id": "7", "status": "in_progress"}]})).success
        result = await writer.invoke({"action": "create", "todos": [{"task": "Next", "status": "pending"}]})
        assert result.success and result.raw_output["items"][-1]["id"] == "8"
        assert reopened.replay().todos[1] == {**items[1], "status": "in_progress"}
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_read_filter_and_missing_id_preserve_snapshot(tools):
    assert (await tools.read.invoke({})).raw_output["items"] == []
    assert (await create(tools, "pending", "completed")).success
    result = await tools.read.invoke({"status": "pending"})
    assert "Task 0" in result.content and "Task 1" not in result.content
    assert result.raw_output["items"] == tools.store.list()
    assert not (await tools.read.invoke({"todo_id": "9"})).success


async def test_write_context_bounded_and_active_item_visible(tools):
    tasks = [{"task": str(i) + "测" * 1500, "status": "in_progress" if i == 99 else "pending"}
             for i in range(100)]
    result = await tools.write.invoke({"action": "create", "todos": tasks})
    assert result.success and len(result.model_context) <= 12000
    assert '"id": "100"' in result.model_context and "todo_read" in result.model_context
    assert len(result.raw_output["items"]) == 100


def test_unknown_source_in_snapshot_does_not_discard_tasks_or_promote_them(tools):
    legacy = _persisted_item("1", status="in_progress")
    optional = {**_persisted_item("2", status="pending"), "source": "optional"}
    items = [{**legacy, "source": "future"}, optional]
    tools.store.restore(items)
    assert tools.store.list() == [legacy, optional]
    assert items[0]["source"] == "future"


def test_file_persistence_and_id_allocation(tmp_path):
    path = tmp_path / "todos.json"
    original = [_persisted_item("5", status="pending", priority="high")]
    path.write_text(json.dumps(original), encoding="utf-8")
    store = TodoStore(persist_path=path)
    created = store.apply_batch("create", [{"task": "Next", "status": "pending"}])
    assert created[1]["id"] == "6" and created[1]["status"] == "pending"
    assert TodoStore(persist_path=path).list() == created
    assert created[0] == original[0]


def test_persistence_load_does_not_rewrite_valid_file(tmp_path):
    path = tmp_path / "todos.json"
    items = [
        _persisted_item("1", status="in_progress"),
        _persisted_item("2", status="pending"),
    ]
    original = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    path.write_text(original, encoding="utf-8")

    store = TodoStore(persist_path=path)

    assert store.list() == items
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("statuses", [["pending", "pending"], ["in_progress", "in_progress"]])
def test_persistence_preserves_active_items(tmp_path, statuses):
    path = tmp_path / "todos.json"
    items = [
        _persisted_item(str(index), status=status)
        for index, status in enumerate(statuses, start=1)
    ]
    path.write_text(json.dumps(items), encoding="utf-8")

    store = TodoStore(persist_path=path)

    assert store.list() == items
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted == items
    recovered = TodoStore()
    recovered.restore(items)
    assert recovered.list() == store.list()
    assert [item["status"] for item in items] == statuses


@pytest.mark.parametrize(
    "items, error",
    [
        ({"id": "1"}, "must be a list"),
        ([42], "must be an object"),
        (
            [
                _persisted_item("1", status="in_progress"),
                _persisted_item("1", status="pending"),
            ],
            "Duplicate todo id",
        ),
        ([_persisted_item("1", status="unknown")], "Invalid status"),
        ([_persisted_item("abc", status="in_progress")], "invalid id"),
        ([_persisted_item("01", status="in_progress")], "invalid id"),
        ([_persisted_item("1", status="cancelled")], "requires a reason"),
        (
            [_persisted_item("1", status="in_progress", priority="urgent")],
            "Invalid priority",
        ),
        (
            [
                {
                    key: value
                    for key, value in _persisted_item(
                        "1",
                        status="in_progress",
                    ).items()
                    if key != "created_at"
                }
            ],
            "created_at",
        ),
    ],
)
def test_persistence_rejects_invalid_records(tmp_path, items, error):
    path = tmp_path / "todos.json"
    path.write_text(json.dumps(items), encoding="utf-8")

    with pytest.raises(ValueError, match=error):
        TodoStore(persist_path=path)


def test_persistence_rejects_malformed_json(tmp_path):
    path = tmp_path / "todos.json"
    path.write_text('[{"id": "1"}', encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid persisted todo state"):
        TodoStore(persist_path=path)


def test_failed_reload_keeps_previous_state_unchanged(tmp_path):
    path = tmp_path / "todos.json"
    store = TodoStore()
    store.apply_batch("create", [{"task": "Existing task", "status": "pending"}])
    previous = store.list()
    path.write_text(
        json.dumps(
            [
                _persisted_item("2", status="in_progress"),
                _persisted_item("3", status="cancelled"),
            ]
        ),
        encoding="utf-8",
    )
    store._persist_path = path

    with pytest.raises(ValueError, match="requires a reason"):
        store._load()

    assert store.list() == previous


async def test_historical_repeated_labels_can_still_be_updated_by_id(tools):
    original = [_persisted_item("1", status="completed"), _persisted_item("2", status="pending")]
    original[1]["task"] = original[0]["task"]
    tools.store.restore(original)
    result = await update(tools, {"id": "2", "status": "in_progress"})
    assert result.success
    assert tools.store.list() == [original[0], {**original[1], "status": "in_progress"}]
    assert not (await tools.write.invoke({"action": "create", "todos": [
        {"task": original[0]["task"], "status": "pending"}
    ]})).success


async def test_retired_actions_rejected_and_next_batch_can_continue(tools):
    assert (await create(tools, "in_progress", "pending")).success
    before = tools.store.list()
    for args in [
        {"action": "set", "todos": [{"task": "Replace", "status": "pending"}]},
        {"action": "transition", "todo_id": "1", "next_todo_id": "2"},
    ]:
        result = await tools.write.invoke(args)
        assert not result.success and tools.store.list() == before
    assert (await update(tools, {"id": "1", "status": "completed"})).success
    assert tools.store.get("2")["status"] == "pending"


async def test_create_and_round_trip_model_ids_without_changing_numeric_ids(tools):
    created = await tools.write.invoke({"action": "create", "todos": [
        {"id": "inspect", "task": "Read", "status": "in_progress"},
        {"id": "2", "task": "Build", "status": "pending"},
        {"id": "check-output", "task": "Check", "status": "pending"},
    ]})
    assert created.success
    assert [row["id"] for row in created.raw_output["items"]] == ["1", "2", "3"]
    restored = TodoStore()
    restored.restore(json.loads(json.dumps(created.raw_output["items"])))
    assert restored.get("inspect") == restored.get("#1") == restored.get("1")
    assert restored.get("check-output")["id"] == "3"
    assert (await tools.read.invoke({"todo_id": "#1"})).success
    assert (await update(tools, {"id": "inspect", "status": "completed"},
                         {"id": "#2", "status": "in_progress"})).success
    assert tools.store.get("1")["status"] == "completed"
    assert tools.store.get("2")["status"] == "in_progress"


async def test_todo_aliases_do_not_guess_or_mutate_on_conflict(tools):
    row = {"id": "build", "task": "Build", "status": "pending"}
    assert (await tools.write.invoke({"action": "create", "todos": [row]})).success
    before = tools.store.list()
    for key in ("1", "#1", "build", "", "02", "##2"):
        assert not (await tools.write.invoke({"action": "create", "todos": [
            {**row, "task": "Other", "id": key},
        ]})).success
    for key in ("#1", "build"):
        assert not (await update(tools, {"id": "1", "task": "Renamed"},
                                 {"id": key, "status": "completed"})).success
    assert not (await update(tools, {"task": "Build", "status": "completed"})).success
    assert tools.store.list() == before
    assert (await update(tools, {"id": "#1", "status": "completed"})).success
    assert not (await update(tools, {"id": "build", "status": "pending"})).success
