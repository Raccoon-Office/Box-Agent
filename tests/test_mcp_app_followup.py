"""Card observations are coalesced without a second network polling loop."""
import asyncio
import json
from pathlib import Path
import re

import pytest

from box_agent.tools import mcp_app_followup as module
from box_agent.tool_result_storage import ToolResultStorage
from box_agent.tools.engine.results import ToolResultPipelineInput, process_tool_result
from box_agent.tools.mcp_app_followup import McpAppFollowupTool, McpAppObservations, model_observation


def result(state="running", *, timestamp=1, task="task-a", output=None):
    return {"content": [{"type": "text", "text": json.dumps({
        "task_id": task, "status": state, "updated_at": timestamp, "result": output,
    })}], "structuredContent": {"private": "card-only"}, "_meta": {"secret": "host-only"}}


def start(store, session="session-a", **kwargs):
    return store.start(session, "card-a", "get_task", {"task_id": "task-a"},
                       ["/status", "/result"], **kwargs)


def observe(store, state="running", **kwargs):
    store.observe("session-a", "card-a", "get_task", {"task_id": "task-a"}, result(state, **kwargs))


async def tick():
    await asyncio.sleep(0)
    await asyncio.sleep(0)


def large_batch_result(states, *, padding=7000, timestamp=1):
    items = [{
        "operation": {"id": f"op-{index}", "status": "submitted"},
        "schema": {"description": "x" * padding},
        "task": {"id": f"task-{index}", "status": state},
        "node": {"id": f"node-{index}", "result": {"items": [
            {"kind": "video", "url": f"https://example.test/{index}/" + "v" * 1300},
        ] if state == "succeeded" else []}},
    } for index, state in enumerate(states)]
    return {"content": [{"type": "text", "text": json.dumps({"batch": {"items": items}, "updated_at": timestamp})}],
            "structuredContent": {"private": "card-only-batch"}, "_meta": {"token": "host-only-token"}}


def batch_paths():
    return [f"/batch/items/{index}/{field}" for index in range(4)
            for field in ("task/status", "node/result/items")]


@pytest.mark.asyncio
async def test_large_batch_updates_wake_wait_through_partial_and_complete_results():
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=batch_paths())
    partial = large_batch_result(("running", "running", "succeeded", "succeeded"))
    third = large_batch_result(("succeeded", "running", "succeeded", "succeeded"))
    complete = large_batch_result(("succeeded",) * 4)
    assert len(partial["content"][0]["text"].encode()) < 32 * 1024
    assert 32 * 1024 < len(third["content"][0]["text"].encode()) < len(complete["content"][0]["text"].encode())
    try:
        for expected, response in [(2, partial), (3, third), (4, complete)]:
            waiting = asyncio.create_task(store.wait(watch))
            await tick()
            assert not waiting.done()
            store.observe("session", "card", "get_batch", {}, response)
            receipt = await asyncio.wait_for(waiting, 1)
            assert receipt["status"] == "changed"
            items = receipt["observation"]["result"]["data"]["batch"]["items"]
            assert sum(item["task"]["status"] == "succeeded" for item in items) == expected
            assert "its operation and any resulting tasks" in receipt["guidance"]
            assert "card-only-batch" not in json.dumps(receipt)
            assert "host-only-token" not in json.dumps(receipt)
        store.observe("session", "card", "get_batch", {}, large_batch_result(("succeeded",) * 4, timestamp=2))
        assert store.consume_update(watch) is None, "unchanged fields still coalesce despite the large body"
        store.stop(watch)
        assert (await store.wait(watch))["status"] == "stopped"
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_large_followup_result_uses_shared_saved_output_without_losing_public_data(tmp_path):
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=batch_paths())
    store.observe("session", "card", "get_batch", {}, large_batch_result(("succeeded",) * 4, padding=24000))
    async def request(arguments, context):
        return await store.wait(watch)
    tool = McpAppFollowupTool(request, lambda: [])
    try:
        args = {"action": "wait", "watch_id": watch.id}
        result = await tool.invoke(args)
        assert result.success and len(result.content) > tool.max_result_size_chars
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=[], tool_call_id="large-followup", tool_name=tool.name, arguments=args,
            result=result, visible_content=result.content, visible_error=None,
            result_storage=ToolResultStorage(tmp_path), tool=tool, session_id="session",
        ))
        assert outcome.model_content.startswith("<persisted-output>")
        saved = Path(re.search(r"Full output saved to: ([^\n]+)", outcome.model_content).group(1))
        assert saved.is_relative_to(tmp_path)
        payload = json.loads(saved.read_text())
        items = payload["observation"]["result"]["data"]["batch"]["items"]
        assert [item["task"]["status"] for item in items] == ["succeeded"] * 4
        assert all(item["node"]["result"]["items"] for item in items)
        assert payload["status"] == "changed"
        for body in [outcome.model_content, saved.read_text()]:
            assert "card-only-batch" not in body and "host-only-token" not in body
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_batched_independent_observations_use_shared_saved_output_budget(tmp_path):
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    for task in ("a", "b"):
        store.observe("session", "card", "get_task", {"task_id": task, "private": "secret-argument"},
                      result("succeeded", task=task, output="x" * 70000))
    async def request(arguments, context):
        return await store.wait(watch)
    tool = McpAppFollowupTool(request, lambda: [])
    try:
        args = {"action": "wait", "watch_id": watch.id}
        response = await tool.invoke(args)
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=[], tool_call_id="independent-results", tool_name=tool.name, arguments=args,
            result=response, visible_content=response.content, visible_error=None,
            result_storage=ToolResultStorage(tmp_path), tool=tool, session_id="session",
        ))
        assert outcome.model_content.startswith("<persisted-output>")
        saved = Path(re.search(r"Full output saved to: ([^\n]+)", outcome.model_content).group(1))
        payload = json.loads(saved.read_text())
        observations = [payload["observation"], *payload["additional_observations"]]
        assert {item["result"]["data"]["task_id"] for item in observations} == {"a", "b"}
        assert all(len(item["result"]["data"]["result"]) == 70000 for item in observations)
        for body in (outcome.model_content, saved.read_text()):
            assert "secret-argument" not in body and "card-only" not in body and "host-only" not in body
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_duplicate_status_and_timestamp_only_changes_do_not_wake_model():
    store = McpAppObservations()
    watch = start(store)
    try:
        observe(store)
        first = await store.wait(watch)
        assert first["status"] == "changed"
        waiting = asyncio.create_task(store.wait(watch))
        await tick()
        observe(store, timestamp=2)
        await tick()
        assert not waiting.done()
        observe(store, "succeeded", timestamp=3, output={"url": "https://example.test/video"})
        completed = await asyncio.wait_for(waiting, 1)
        assert completed["observation"]["result"]["data"]["status"] == "succeeded"
    finally:
        store.close_session("session-a")


@pytest.mark.asyncio
async def test_busy_model_receives_only_latest_observation_and_other_cards_are_isolated():
    store = McpAppObservations()
    watch = start(store)
    try:
        for state in ("queued", "running", "succeeded"):
            observe(store, state)
        store.observe("session-b", "card-a", "get_task", {"task_id": "task-a"}, result("foreign-session"))
        store.observe("session-a", "card-b", "get_task", {"task_id": "task-a"}, result("foreign-card"))
        receipt = await store.wait(watch)
        assert receipt["observation"]["result"]["data"]["status"] == "succeeded"
        assert "card-only" not in json.dumps(receipt) and "host-only" not in json.dumps(receipt)
    finally:
        store.close_session("session-a")
        store.close_session("session-b")


@pytest.mark.asyncio
async def test_pending_card_still_waits_beyond_five_minutes_until_result_or_cancel(monkeypatch):
    store = McpAppObservations()
    watch = start(store)
    pending = asyncio.create_task(store.wait(watch))
    await tick()
    loop = asyncio.get_running_loop()
    clock = loop.time
    try:
        with monkeypatch.context() as patch:
            patch.setattr(loop, "time", lambda: clock() + 601)
            await tick()
            assert not pending.done()
            assert store.get("session-a", watch.id).status == "active"
            assert start(store) is watch
            observe(store, "succeeded")
            receipt = await pending
            assert receipt["observation"]["result"]["data"]["status"] == "succeeded"
            assert "remaining_seconds" not in receipt
    finally:
        store.close_session("session-a")
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_keeps_last_verified_result_and_does_not_resume_on_late_updates():
    store = McpAppObservations()
    watch = start(store)
    observe(store, "succeeded")
    await store.wait(watch)
    store.stop(watch)
    observe(store, "running")
    assert (await store.wait(watch))["status"] == "stopped"
    assert watch.latest.value["data"]["status"] == "succeeded"
    assert start(store) is watch
    store.close_session("session-a")


@pytest.mark.asyncio
async def test_cancelling_a_wait_does_not_cancel_another_session():
    store = McpAppObservations()
    first, second = start(store), start(store, session="session-b")
    pending = asyncio.create_task(store.wait(first))
    await tick()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert first.status == "cancelled"
    store.observe("session-b", "card-a", "get_task", {"task_id": "task-a"}, result("succeeded"))
    assert (await store.wait(second))["status"] == "changed"
    store.close_session("session-a")
    store.close_session("session-b")


@pytest.mark.asyncio
async def test_only_closing_last_known_view_allows_takeover_and_reopen_revokes_it():
    store = McpAppObservations()
    watch = start(store)
    store.view("session-a", "card-a", "unknown", False)
    assert not store.card_closed(watch)
    store.view("session-a", "card-a", "one", True)
    store.view("session-a", "card-a", "two", True)
    pending = asyncio.create_task(store.wait(watch))
    await tick()
    store.view("session-a", "card-a", "one", False)
    await tick()
    assert not pending.done()
    store.view("session-a", "card-a", "two", False)
    assert (await asyncio.wait_for(pending, 1))["status"] == "card_closed"
    tool = McpAppFollowupTool(lambda *_: None, lambda: [watch.id])
    gate = await tool.create_completion_gate(module.CompletionContext((), lambda: False))
    issue = await gate.check()
    assert issue.code == "MCP_APP_FOLLOWUP_PENDING" and watch.id in issue.message
    assert "wait for expected updates while open" in issue.message
    assert "eligible read-only query when card_closed is true" in issue.message
    assert "report unconfirmed outcomes and stop" in issue.message
    store.view("session-a", "card-a", "new", True)
    assert not store.card_closed(watch)
    store.close_session("session-a")
    assert not store.watches and not store.views and not store.recent


@pytest.mark.asyncio
async def test_private_only_results_report_unavailable_without_inventing_state():
    assert model_observation({"structuredContent": {"status": "completed"}, "content": []}) is None
    store = McpAppObservations()
    watch = start(store)
    store.observe("session-a", "card-a", "get_task", {"task_id": "task-a"}, {"content": []})
    value = await store.wait(watch)
    assert value["status"] == "observation_unavailable"
    assert value["observation"]["result"] is None
    assert watch.status == "active"
    store.close_session("session-a")


@pytest.mark.parametrize("is_error", [False, True])
def test_large_plain_public_text_is_preserved_for_normal_tool_result_handling(is_error):
    text = "公开错误或结果" * 6000
    value = model_observation({"content": [{"type": "text", "text": text}], "isError": is_error,
                               "structuredContent": {"private": "hidden"}, "_meta": {"token": "hidden"}})
    assert value == {"data": text, "is_error": is_error}


@pytest.mark.asyncio
async def test_unknown_status_and_query_errors_remain_observations_not_terminal_states():
    store = McpAppObservations()
    watch = start(store)
    observe(store, "custom-stage")
    assert (await store.wait(watch))["observation"]["result"]["data"]["status"] == "custom-stage"
    error = result("custom-stage")
    error["isError"] = True
    store.observe("session-a", "card-a", "get_task", {"task_id": "task-a"}, error)
    assert (await store.wait(watch))["observation"]["result"]["is_error"] is True
    assert watch.status == "active"
    observe(store, "running")
    resumed = await asyncio.wait_for(store.wait(watch), 1)
    assert resumed["observation"]["result"]["data"]["status"] == "running"
    store.close_session("session-a")


@pytest.mark.asyncio
async def test_watch_ids_are_session_owned_and_memory_is_bounded():
    store = McpAppObservations()
    watch = start(store)
    with pytest.raises(ValueError, match="UNAVAILABLE"):
        store.get("other-session", watch.id)
    for i in range(100):
        store.observe("session-a", "card-a", "get_task", {"task_id": str(i)}, result())
    assert len(store.recent["session-a"]) == module.MAX_OBSERVATIONS
    for i in range(module.MAX_WATCHES - 1):
        store.start("session-a", str(i))
    with pytest.raises(ValueError, match="LIMIT"):
        store.start("session-a", "too-many")
    store.close_session("session-a")


@pytest.mark.asyncio
async def test_late_older_query_cannot_overwrite_newer_state():
    store = McpAppObservations()
    watch = start(store)
    args = {"task_id": "task-a"}
    store.observe("session-a", "card-a", "get_task", args, result("succeeded"), started_at=20)
    store.observe("session-a", "card-a", "get_task", args, result("running"), started_at=10)
    assert (await store.wait(watch))["observation"]["result"]["data"]["status"] == "succeeded"
    store.close_session("session-a")


@pytest.mark.asyncio
async def test_card_private_arguments_are_never_returned_to_model():
    store = McpAppObservations()
    watch = start(store)
    store.observe("session-a", "card-a", "get_task", {"task_id": "task-a", "confirmation_token": "card-private-token"}, result())
    receipt = await store.wait(watch)
    assert receipt["observation"]["match_arguments"] == {"task_id": "task-a"}
    assert "card-private-token" not in json.dumps(receipt)
    assert "confirmation_token" not in json.dumps(receipt)
    store.close_session("session-a")


@pytest.mark.asyncio
async def test_refining_task_selection_reuses_watch_and_cannot_resurrect_after_stop():
    store = McpAppObservations()
    first = store.start("session-a", "card-a")
    selected = store.start("session-a", "card-a", "get_task", {"task_id": "known-now"})
    assert selected is first and selected.status == "active"
    store.stop(first)
    refined = store.start("session-a", "card-a", "get_batch", {"batch_id": "known-now"})
    assert refined is first and refined.status == "stopped"
    store.close_session("session-a")


@pytest.mark.asyncio
async def test_start_selects_newest_request_across_optional_argument_variants():
    store = McpAppObservations()
    store.observe("session-a", "card-a", "get_task", {"task_id": "task-a", "include_output": True},
                  result("succeeded"), started_at=20)
    store.observe("session-a", "card-a", "get_task", {"task_id": "task-a", "include_output": False},
                  result("running"), started_at=10)
    watch = start(store)
    try:
        receipt = await store.wait(watch)
        assert receipt["observation"]["result"]["data"]["status"] == "succeeded"
        older = receipt["additional_observations"]
        assert len(older) == 1 and older[0]["status"] == "context_update"
        assert older[0]["earlier_request"] is True
        assert older[0]["result"]["data"]["status"] == "running"
        assert watch.latest.started_at == 20
        assert watch.delivered.started_at == 20
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session-a")


@pytest.mark.asyncio
async def test_late_reply_burst_does_not_evict_newer_terminal_state_before_start():
    store = McpAppObservations()
    store.observe("session-a", "card-a", "get_task", {"task_id": "task-a", "include_output": True},
                  result("succeeded"), started_at=1000)
    for index in range(module.MAX_OBSERVATIONS + 1):
        store.observe("session-a", "card-a", "get_task", {"task_id": "task-a", "page": index},
                      result("running"), started_at=index)
    watch = start(store)
    try:
        receipt = await store.wait(watch)
        assert receipt["observation"]["result"]["data"]["status"] == "succeeded"
        assert len(receipt["additional_observations"]) == module.MAX_OBSERVATIONS - 1
        assert all(item["earlier_request"] for item in receipt["additional_observations"])
        assert len(store.recent["session-a"]) == module.MAX_OBSERVATIONS
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session-a")


@pytest.mark.asyncio
async def test_delivered_state_is_kept_when_cache_and_source_arguments_change():
    store = McpAppObservations()
    watch = start(store)
    arguments = {"task_id": "task-a", "read_context": {"items": ["old"]}}
    store.observe("session-a", "card-a", "get_task", arguments, result("running"))
    await store.wait(watch)
    arguments["read_context"]["items"].append("new")
    store.observe("session-a", "card-a", "get_task", arguments, result("succeeded"))
    try:
        assert watch.delivered.arguments["read_context"] == {"items": ["old"]}
        assert (await store.wait(watch))["observation"]["result"]["data"]["status"] == "succeeded"
    finally:
        store.close_session("session-a")


@pytest.mark.asyncio
async def test_final_card_decisions_are_scoped_to_session_and_current_turn():
    store = McpAppObservations()
    store.resolve_card("session-a", "display-card")
    assert store.handled_cards("session-a") == {"display-card"}
    assert store.handled_cards("session-b") == set()
    watch = start(store)
    assert "card-a" in store.handled_cards("session-a")
    store.stop(watch, "expired")
    assert "card-a" in store.handled_cards("session-a")
    store.end_turn("session-a")
    assert not store.handled_cards("session-a") and not store.resolved


def card_result(**data):
    return {"content": [{"type": "text", "text": json.dumps(data)}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_tool,terminal_data", [
    ("cancel_generation", {"operation": {"status": "cancelled"}}),
    ("get_task", {"task": {"status": "succeeded", "output": "fixture-video"}}),
])
async def test_card_subscription_accepts_confirmation_and_terminal_from_different_tools(terminal_tool, terminal_data):
    store = McpAppObservations()
    store.observe("session", "card", "get_generation", {}, card_result(operation={"status": "pending"}))
    watch = store.start("session", "card", "get_generation", {"operation_id": "op"},
                        ["/data/operation/status", "/data/task/status"])
    try:
        assert watch.compare_paths == ("/operation/status", "/data/task/status")
        # Select the future task field explicitly; the pending result does not
        # contain it yet, so the runtime cannot guess its intended root.
        store.configure(watch, ["/operation/status", "/task/status", "/task/output"])
        await store.wait(watch)
        waiting = asyncio.create_task(store.wait(watch))
        await tick()
        store.observe("session", "card", "confirm_generation", {"operation_id": "op", "private": "hidden"},
                      card_result(operation={"status": "submitted"}, task={"status": "running"}))
        assert (await asyncio.wait_for(waiting, 0.5))["observation"]["tool_name"] == "confirm_generation"
        waiting = asyncio.create_task(store.wait(watch))
        await tick()
        store.observe("session", "card", terminal_tool, {"task_id": "new-task"}, card_result(**terminal_data))
        receipt = await asyncio.wait_for(waiting, 0.5)
        assert receipt["observation"]["result"]["data"] == terminal_data
        assert "hidden" not in json.dumps(receipt)
        assert watch.status == "active"  # Only the model interprets business terminal states.
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_cancelled_batch_keeps_card_stop_guidance_in_large_receipt_preview():
    from box_agent.tool_result_storage import generate_preview

    store = McpAppObservations()
    watch = store.start("session", "card")
    try:
        store.observe("session", "card", "get_batch", {}, card_result(items=["pending"] * 4))
        await store.wait(watch)
        store.observe("session", "card", "cancel", {}, card_result(id=1, status="cancelled"))
        partial = await store.wait(watch)
        assert partial["status"] == "context_update"
        assert "every item on this card has a verified final outcome" in partial["guidance"]

        for index in range(2, 5):
            store.observe("session", "card", "cancel", {"id": index}, card_result(id=index, status="cancelled"))
        store.observe("session", "card", "get_batch", {}, card_result(items=["cancelled"] * 4, details="x" * 70000))
        receipt = await store.wait(watch)
        assert receipt["status"] == "changed" and len(receipt["additional_observations"]) == 3
        assert not receipt["card_closed"] and watch.status == "active"
        preview, truncated = generate_preview(json.dumps(receipt))
        assert truncated and receipt["guidance"] in preview
        assert "including cancellation" in preview and "stop with watch_id" in preview
        assert "even if the card stays open or the broader request continues" in preview
        assert "observation and all additional_observations together" in preview
        assert "wait or stop" not in preview and "report_execution_result" not in preview
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_new_result_shape_is_delivered_without_overwriting_state_and_can_be_selected():
    store = McpAppObservations()
    store.observe("session", "card", "get_generation", {}, card_result(operation={"status": "pending"}))
    watch = store.start("session", "card", compare_paths=["/operation/status"])
    try:
        await store.wait(watch)
        store.observe("session", "card", "get_model", {}, card_result(models=["example"]))
        metadata = await store.wait(watch)
        assert metadata["status"] == "context_update"
        assert watch.latest.value["data"] == {"operation": {"status": "pending"}}
        store.observe("session", "card", "get_task", {"id": "task"}, card_result(task={"status": "running"}))
        update = await store.wait(watch)
        assert update["status"] == "context_update" and update["observation"]["tool_name"] == "get_task"
        store.configure(watch, ["/operation/status", "/task/status"])
        assert not watch.has_change()  # Refinement does not redeliver already observed running state.
        store.observe("session", "card", "get_task", {"id": "task"}, card_result(task={"status": "succeeded"}))
        store.observe("session", "card", "get_model", {}, card_result(models=["another"]))
        final = await store.wait(watch)
        assert final["status"] == "changed"
        assert final["observation"]["result"]["data"]["task"]["status"] == "succeeded"
        assert final["additional_observations"][0]["result"]["data"] == {"models": ["another"]}
        assert store.consume_update(watch) is None
        store.stop(watch)
        assert "observation" not in await store.wait(watch)
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_selector_errors_are_actionable_and_leave_existing_watch_unchanged():
    store = McpAppObservations()
    observe(store)
    watch = start(store)
    try:
        await store.wait(watch)
        with pytest.raises(ValueError, match="COMPARE_PATH_NOT_FOUND"):
            store.configure(watch, ["/unknown/status"])
        assert watch.compare_paths == ("/status", "/result")
        store.configure(watch, ["/data/status"])
        assert watch.compare_paths == ("/status",)
        observe(store, "succeeded")
        assert (await store.wait(watch))["observation"]["result"]["data"]["status"] == "succeeded"
    finally:
        store.close_session("session-a")


@pytest.mark.asyncio
async def test_empty_pointer_tracks_plain_text():
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=[""])
    try:
        store.observe("session", "card", "status", {}, {"content": [{"type": "text", "text": "Rendering"}]})
        assert (await store.wait(watch))["observation"]["result"]["data"] == "Rendering"
        store.observe("session", "card", "status", {}, {"content": [{"type": "text", "text": "Ready"}]})
        assert (await store.wait(watch))["observation"]["result"]["data"] == "Ready"
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_terminal_task_is_not_erased_by_later_unchanged_operation_result():
    store = McpAppObservations()
    store.observe("session", "card", "get_operation", {}, card_result(operation={"status": "submitted"}), started_at=1)
    watch = store.start("session", "card", compare_paths=["/operation/status", "/task/status"])
    try:
        await store.wait(watch)
        store.observe("session", "card", "get_task", {}, card_result(task={"status": "succeeded"}), started_at=2)
        store.observe("session", "card", "get_operation", {}, card_result(operation={"status": "submitted"}), started_at=3)
        update = store.consume_update(watch)
        assert update is not None
        assert update["observation"]["result"]["data"]["task"]["status"] == "succeeded"
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{"models": ["chosen"]}, {"task": {"status": "succeeded"}}])
async def test_late_distinct_context_is_delivered_once_without_overwriting_state(data):
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    try:
        store.observe("session", "card", "get_status", {}, card_result(status="running"), started_at=20)
        await store.wait(watch)
        store.observe("session", "card", "other_tool", {}, card_result(**data), started_at=10)
        update = store.consume_update(watch)
        assert update["status"] == "context_update"
        assert update["observation"]["result"]["data"] == data
        assert watch.latest.value["data"] == {"status": "running"}
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_missing_selected_field_is_delivered_without_guessing_business_meaning():
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status", "/output"])
    try:
        store.observe("session", "card", "get_task", {}, card_result(status="running", output="preview"))
        await store.wait(watch)
        store.observe("session", "card", "get_task", {}, card_result(status="running"))
        update = store.consume_update(watch)
        assert update["observation"]["result"]["data"] == {"status": "running"}
        assert watch.status == "active"
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_refining_paths_after_error_does_not_redeliver_previous_state_or_error():
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    try:
        store.observe("session", "card", "get_task", {}, card_result(status="running"))
        await store.wait(watch)
        store.observe("session", "card", "get_task", {}, {**card_result(error="retryable"), "isError": True})
        assert store.consume_update(watch)["status"] == "context_update"
        store.configure(watch, ["/status"])
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
async def test_older_query_argument_variant_is_context_without_regressing_newer_state(late):
    store = McpAppObservations()
    def publish(state, started_at, details):
        store.observe("session", "card", "get_task", {"id": "same-task", "details": details},
                      card_result(status=state), started_at=started_at)
    publish("succeeded", 20, True)
    if not late:
        publish("running", 10, False)
    watch = store.start("session", "card", compare_paths=["/status"])
    try:
        receipt = store.consume_update(watch)
        assert receipt["observation"]["result"]["data"]["status"] == "succeeded"
        if late:
            publish("running", 10, False)
            older = store.consume_update(watch)
            assert older["status"] == "context_update"
            observation = older["observation"]
        else:
            observation, = receipt["additional_observations"]
            assert observation["status"] == "context_update"
        assert observation["earlier_request"] is True
        assert observation["result"]["data"]["status"] == "running"
        assert watch.latest.value["data"]["status"] == "succeeded"
        assert watch.delivered.value["data"]["status"] == "succeeded"
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_context_cache_eviction_cannot_replay_the_last_delivered_state():
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    try:
        store.observe("session", "card", "get_task", {}, card_result(status="running"), started_at=1)
        assert store.consume_update(watch)["status"] == "changed"
        for index in range(module.MAX_OBSERVATIONS):
            store.observe("session", "card", "get_model", {"page": index},
                          card_result(models=[index]), started_at=index + 2)
            assert store.consume_update(watch)["status"] == "context_update"
        for _ in range(3):
            assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("states", [("succeeded", "running"), ("succeeded", "succeeded"), ("running", "running")])
async def test_independent_tasks_share_one_receipt_and_keep_separate_comparison_baselines(reverse, states):
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    tasks = list(zip(("a", "b"), states, (10, 20)))
    try:
        for task, status, started in reversed(tasks) if reverse else tasks:
            store.observe("session", "card", "get_task", {"task_id": task, "private": f"secret-{task}"},
                          result(status, task=task), started_at=started)
        receipt = await store.wait(watch)
        observations = [receipt["observation"], *receipt["additional_observations"]]
        assert {item["result"]["data"]["task_id"]: item["result"]["data"]["status"]
                for item in observations} == dict(zip(("a", "b"), states))
        assert "secret-" not in json.dumps(receipt)
        assert "card-only" not in json.dumps(receipt) and "host-only" not in json.dumps(receipt)
        assert store.consume_update(watch) is None
        store.configure(watch, ["/status", "/result"])
        assert store.consume_update(watch) is None
        for task, status, started in tasks:
            store.observe("session", "card", "get_task", {"task_id": task, "private": f"secret-{task}"},
                          result(status, task=task, timestamp=2), started_at=started + 20)
        assert store.consume_update(watch) is None, "unchanged tasks must use their own delivered baseline"
        store.observe("session", "card", "get_task", {"task_id": "a", "private": "secret-a"},
                      result(states[0], task="a", output="new-result"), started_at=50)
        changed = await store.wait(watch)
        assert changed["observation"]["result"]["data"]["result"] == "new-result"
        assert "additional_observations" not in changed
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_late_independent_task_terminal_is_delivered_once_as_context():
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    try:
        store.observe("session", "card", "get_task", {"task_id": "b"}, result(task="b"), started_at=20)
        await store.wait(watch)
        store.observe("session", "card", "get_task", {"task_id": "a"}, result("succeeded", task="a"), started_at=10)
        receipt = await store.wait(watch)
        assert receipt["status"] == "context_update"
        assert receipt["observation"]["earlier_request"] is True
        assert receipt["observation"]["result"]["data"]["task_id"] == "a"
        assert receipt["observation"]["result"]["data"]["status"] == "succeeded"
        assert watch.latest.value["data"]["task_id"] == watch.delivered.value["data"]["task_id"] == "b"
        assert store.consume_update(watch) is None
        store.stop(watch)
        store.observe("session", "card", "get_task", {"task_id": "c"}, result("succeeded", task="c"))
        assert "observation" not in await store.wait(watch)
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_full_batch_and_last_known_state_do_not_replay_after_acknowledgement():
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    try:
        for index in range(module.MAX_OBSERVATIONS):
            store.observe("session", "card", "get_task", {"task": index}, result(task=str(index)), started_at=index)
        store.observe("session", "card", "get_task", {"task": module.MAX_OBSERVATIONS - 1},
                      {**card_result(error="retryable"), "isError": True}, started_at=100)
        receipt = await store.wait(watch)
        assert len(receipt["additional_observations"]) == module.MAX_OBSERVATIONS
        assert len(watch.delivered_updates) <= module.MAX_OBSERVATIONS + 1
        for _ in range(4):
            assert store.consume_update(watch) is None, "a consumed current source must not lose its acknowledgement"
        store.configure(watch, ["/status", "/result"])
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [17, 20])
async def test_old_state_and_error_baselines_cannot_evict_current_consumed_sources(count):
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    try:
        for index in range(count):
            store.observe("session", "card", "get_task", {"task": index}, result(task=str(index)), started_at=index)
        await store.wait(watch)
        for index in range(1, count):
            store.observe("session", "card", "get_task", {"task": index},
                          {**card_result(error="retryable"), "isError": True}, started_at=100 + index)
        errors = await store.wait(watch)
        assert errors["status"] == "context_update"
        assert len(errors["additional_observations"]) == count - 2
        assert len(watch.delivered_updates) <= module.MAX_OBSERVATIONS + 1
        for _ in range(4):
            assert store.consume_update(watch) is None
        store.configure(watch, ["/status", "/result"])
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_refined_paths_merge_delivered_categories_without_replaying_them():
    store = McpAppObservations()
    watch = store.start("session", "card", compare_paths=["/status"])
    try:
        store.observe("session", "card", "get_task", {}, card_result(phase="running"), started_at=1)
        assert (await store.wait(watch))["status"] == "context_update"
        store.observe("session", "card", "get_task", {}, card_result(status="succeeded"), started_at=2)
        await store.wait(watch)
        store.configure(watch, [""])
        assert len(watch.delivered_updates) == 1
        assert watch.delivered_updates[0].started_at == 2
        assert store.consume_update(watch) is None
    finally:
        store.close_session("session")


@pytest.mark.asyncio
async def test_watch_rules_arrive_with_start_instead_of_every_request():
    """Post-registration rules are disclosed once by start, not in the always-sent description."""
    store = McpAppObservations()

    async def request(arguments, context):
        if arguments["action"] == "start":
            return store.receipt(store.start("session", arguments["tool_call_id"]))
        return {"tool_call_id": arguments["tool_call_id"], "status": "stopped", "disposition": "final"}

    tool = McpAppFollowupTool(request, lambda: [])
    for phrase in ("give the handoff only once", "no business task ID", "display-only card with no pending work",
                   "stop requires tool_call_id", "Check the start result", "watch_id for wait, query or stop"):
        assert phrase in tool.description
    assert "/task/status" not in tool.description
    assert "/task/status" in tool.parameters["properties"]["compare_paths"]["description"]
    assert "last_observation is historical" not in tool.description
    assert "Keep calling wait" not in tool.description
    assert "report_execution_result" in tool.description

    started = json.loads((await tool.invoke({"action": "start", "tool_call_id": "card"})).content)
    assert started["guide"] == module.FOLLOWUP_WATCH_GUIDE
    for phrase in ("last_observation is historical", "readOnlyHint=true", "age_seconds",
                   "unknown outcome or a failed query, wait only with evidence",
                   "An open view alone is insufficient", "Never wait for possible future edits or retries",
                   "While card_closed is true, do not call wait", "report unresolved outcomes as unconfirmed",
                   "observation_unavailable means this result lacks public data. The watch remains active"):
        assert phrase in started["guide"]

    stopped = json.loads((await tool.invoke(
        {"action": "stop", "tool_call_id": "card", "disposition": "final", "reason": "done"})).content)
    assert "guide" not in stopped


@pytest.mark.asyncio
@pytest.mark.parametrize("padding", [0, 70000])
async def test_start_guide_survives_large_card_results(tmp_path, padding):
    """The watch guide reaches the model whole; only the card result part is previewed."""
    store = McpAppObservations()
    store.observe("session", "card", "get_batch", {}, large_batch_result(("running",) * 4, padding=padding))

    async def request(arguments, context):
        return store.receipt(store.start("session", arguments["tool_call_id"], compare_paths=batch_paths()))

    tool = McpAppFollowupTool(request, lambda: [])
    try:
        args = {"action": "start", "tool_call_id": "card"}
        result = await tool.invoke(args)
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=[], tool_call_id="guided-start", tool_name=tool.name, arguments=args,
            result=result, visible_content=result.content, visible_error=None,
            result_storage=ToolResultStorage(tmp_path), tool=tool, session_id="session",
        ))
        if padding:
            assert outcome.model_content.startswith("<persisted-output>")
            assert module.FOLLOWUP_WATCH_GUIDE in outcome.model_content  # every rule, including the last ones
            assert '"watch_id"' in outcome.model_content  # the head of the receipt is still previewed
            saved = Path(re.search(r"Full output saved to: ([^\n]+)", outcome.model_content).group(1))
            payload = json.loads(saved.read_text())
            assert len(saved.read_text()) > 70000
        else:
            payload = json.loads(outcome.model_content)
        assert payload["guide"] == module.FOLLOWUP_WATCH_GUIDE and payload["watch_id"]
    finally:
        store.close_session("session")


def test_pinned_preview_needs_an_opted_in_field_and_respects_its_limit():
    from box_agent.tool_result_storage import PINNED_PREVIEW_MAX_CHARS, generate_pinned_preview, generate_preview

    body = {"data": "x" * 10000}
    pinned = json.dumps({"guide": "Read observation and additional_observations together.", **body})
    # Not opted in: a top-level guide is ordinary data.
    assert generate_pinned_preview(pinned, 1000) == generate_preview(pinned, 1000)
    preview, more = generate_pinned_preview(pinned, 1000, field="guide")
    assert more and preview.startswith("guide (kept whole):\nRead observation and additional_observations together.")
    # A total limit counts the pinned text; when it cannot fit, the plain preview is used.
    assert len(generate_pinned_preview(pinned, 1000, field="guide", total_limit=300)[0]) <= 300
    assert generate_pinned_preview(pinned, 1000, field="guide", total_limit=40) == generate_preview(pinned, 40)
    for content in ("not json " * 2000, json.dumps(body), json.dumps({"guide": "g" * (PINNED_PREVIEW_MAX_CHARS + 1), **body}),
                    json.dumps([{"guide": "g"}, "x" * 10000])):
        assert generate_pinned_preview(content, 1000, field="guide") == generate_preview(content, 1000)
    assert generate_pinned_preview('{"guide": "g"}', 1000, field="guide") == ('{"guide": "g"}', False)


def _fresh_batch(name, count, guide_chars, data_chars):
    from box_agent.schema import Message

    return [Message(role="tool", name=name, tool_call_id=f"{name}-{index}", content=json.dumps(
        {"guide": "g" * guide_chars, "data": f"{index}-" + "d" * data_chars})) for index in range(count)]


@pytest.mark.parametrize("pinned_tool", [False, True])
@pytest.mark.parametrize(("guide_chars", "data_chars"), [(2600, 5400), (3000, 2600), (3500, 1500)])
def test_batch_budget_counts_pinned_guides_and_ignores_other_tools(tmp_path, pinned_tool, guide_chars, data_chars):
    """16 fresh results over a 50,000-char budget: a pinned guide never pushes the batch past it."""
    from types import SimpleNamespace

    from box_agent.tool_result_storage import ToolResultStorage

    tool = (McpAppFollowupTool(lambda *_: None, lambda: []) if pinned_tool
            else SimpleNamespace(name="plain_lookup"))
    # A guide longer than the data used to make the saved preview as large as the
    # original, so the batch stayed above budget (53,030 / 59,958 chars here).
    messages = _fresh_batch(tool.name, 16, guide_chars=guide_chars, data_chars=data_chars)
    storage = ToolResultStorage(tmp_path / "results", aggregate_budget=50_000)
    outcome = storage.enforce_fresh_budget(messages, tools={tool.name: tool}, session_id="batch")
    total = sum(len(message.content) for message in messages)
    assert outcome.persisted_count and total <= 50_000 and outcome.remaining_chars == total
    if not pinned_tool:
        # Ordinary tools keep the plain head/tail preview, even with a top-level "guide".
        assert not any("guide (kept whole)" in message.content for message in messages)
