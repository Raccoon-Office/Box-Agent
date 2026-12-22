"""A result becomes model history before its resource coverage is registered."""

import pytest

from box_agent.context_resources import ContextResourceLedger, ResourceClass, ResourceDescriptor
from box_agent.kernel.tool_result_pipeline import ToolResultPipelineInput, process_tool_result
from box_agent.schema import Message
from box_agent.tool_result_storage import ToolResultStorage
from box_agent.tools.base import ToolResult


def test_submitted_results_before_local_reply_stay_stable_after_cancel_and_reopen(tmp_path):
    from contextlib import closing
    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.session_log import SessionLog

    call = ToolCall(id="pending", type="function", function=FunctionCall(name="read_file", arguments={}))
    messages = [Message(role="assistant", content="", tool_calls=[call]),
                Message(role="tool", tool_call_id=call.id, name="read_file", content="x" * 60_000),
                Message(role="user", content="blocked phrase", input_facts={
                    "kind": "user_supplement", "policy": {"local_reply": "Local refusal"},
                }),
                Message(role="assistant", content="Local refusal", runtime_kind="local_reply")]
    with closing(SessionLog.create(tmp_path, session_id="submitted-local", cwd=tmp_path)) as log:
        log.append("turn/start", {"turn": 1})
        log.append_unlogged_messages(messages, turn=1, step=1)
        assert not log.replay().messages[1]._tool_result_submitted
        log.append("request/header", {"turn": 1, "step": 2})
        log.append("turn/end", {"turn": 1, "reason": {"kind": "aborted"}})
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="submitted-local", cwd=tmp_path)) as log:
        restored = log.replay().messages
        assert restored[1]._tool_result_submitted
        assert not restored[-1].is_model_response
        outcome = ToolResultStorage(tmp_path / "results", aggregate_budget=50_000).enforce_fresh_budget(
            restored, tools={}, session_id="submitted-local",
        )
        assert outcome.fresh_count == outcome.persisted_count == 0
        assert restored[1].content == "x" * 60_000


def test_private_image_payload_reaches_committer_without_public_serialization(tmp_path):
    from box_agent.api.run import _json_value

    blocks = [{"type": "input_image", "media_type": "image/png", "data": "cGl4ZWxz"}]
    result = ToolResult(success=True, content="Image loaded.", image_content=blocks,
                        image_source="image_inspect", image_context_eligible=False)
    committed = []
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="image-1", tool_name="inspect_images", arguments={},
        result=result, visible_content=result.content, visible_error=None,
        result_storage=ToolResultStorage(tmp_path),
        commit_result=lambda message, event, step: committed.append(event),
    ))
    assert committed[0] is outcome.events[0]
    assert committed[0].image_content == blocks
    assert committed[0].image_source == "image_inspect"
    assert not committed[0].image_context_eligible
    assert "image_content" not in result.model_dump()
    assert "image_content" not in _json_value(committed[0])
    assert "cGl4ZWxz" not in repr(committed[0])


@pytest.mark.parametrize("commit_fails", [False, True], ids=["committed", "commit-failed"])
def test_pipeline_commits_once_before_registering_resource_history(tmp_path, commit_fails):
    messages = [Message(role="user", content="Read the fixture.")]
    ledger = ContextResourceLedger()
    descriptor = ResourceDescriptor(
        resource_id="fixture.txt", content_version="a" * 64,
        start_line=1, end_line=1, total_lines=1,
        resource_class=ResourceClass.RECONSTRUCTABLE,
    )
    result = ToolResult(
        success=True, content="The original file content.",
        raw_output={
            "truncated": False,
            "context_resource": descriptor.as_raw_output(),
            "mcp_inline_images": [{"data": "aW1hZ2U=", "mime_type": "image/png"}],
        },
    )
    commits = []

    def commit(message, event, step):
        assert len(messages) == 1
        assert ledger.source("read-1") is None
        assert event.raw_output["mcp_inline_images"] == [
            {"mime_type": "image/png", "encoded_chars": 8},
        ]
        commits.append((message, event, step))
        if commit_fails:
            raise RuntimeError("result commit failed")
        messages.append(message)

    pipeline_input = ToolResultPipelineInput(
        messages=messages, tool_call_id="read-1", tool_name="read_file",
        arguments={"path": "fixture.txt"}, result=result,
        visible_content=result.content, visible_error=None,
        result_storage=ToolResultStorage(tmp_path), resource_ledger=ledger,
        step=7, commit_result=commit,
    )
    if commit_fails:
        with pytest.raises(RuntimeError, match="result commit failed"):
            process_tool_result(pipeline_input)
        assert len(messages) == 1
        assert ledger.source("read-1") is None
    else:
        outcome = process_tool_result(pipeline_input)
        assert len(messages) == 2
        assert messages[-1] is outcome.tool_message is commits[0][0]
        assert outcome.events[0] is commits[0][1]
        assert ledger.source("read-1") is not None
    assert len(commits) == 1
    assert commits[0][2] == 7
    assert result.raw_output["mcp_inline_images"][0]["data"] == "aW1hZ2U="


@pytest.mark.parametrize("with_system", [False, True])
@pytest.mark.parametrize("targeted", [False, True], ids=["legacy", "targeted"])
def test_budget_commits_custom_store_edits_before_changing_live_results(
    tmp_path, caplog, with_system, targeted,
):
    from types import SimpleNamespace

    from box_agent.kernel.tool_messages import ToolMessageCommitter, session_log_messages
    from box_agent.session_log import SessionLog

    original = Message(role="tool", tool_call_id="one", name="lookup", content="full result")
    messages = [Message(role="user", content="look up"), original]
    if with_system:
        messages.insert(0, Message(role="system", content="base"))
    log = SessionLog.create(tmp_path, session_id="budget", cwd=tmp_path)
    writes = []

    class Store:
        append_unlogged_messages = log.append_unlogged_messages

        def replace_surface(self, surface, **kwargs):
            writes.append(("full", surface))
            return log.replace_surface(surface, **kwargs)

        def flush(self):
            assert messages[-1] is original
            log.flush()

    store = Store()
    if targeted:
        def replace_one(index, message, **kwargs):
            writes.append(("one", index, kwargs))
            return log.replace_surface_message(index, message, **kwargs)

        store.replace_surface_message = replace_one

    class Budget:
        def enforce_fresh_budget(self, surface, **kwargs):
            assert surface is not messages
            surface[-1] = surface[-1].model_copy(update={"content": "bounded"})
            # Third-party outcomes predate per-message edit metadata.
            return SimpleNamespace(persisted_count=1)

    try:
        committer = ToolMessageCommitter(messages, store, turn=2)
        committer.apply_fresh_budget(Budget(), tools={}, session_id="budget", step=3)
        assert messages[-1].content == "bounded"
        assert log.replay().messages == session_log_messages(messages)
        if targeted:
            assert writes == [("one", 1, {
                "turn": 2, "step": 3, "edit": {"reason": "tool_result_budget"},
            })]
        else:
            assert writes == [("full", session_log_messages(messages))]
        assert not caplog.records
    finally:
        log.close()


def test_failed_budget_flush_leaves_live_result_unchanged():
    from box_agent.kernel.tool_messages import ToolMessageCommitter

    original = Message(role="tool", tool_call_id="c", content="original")
    messages = [original]

    class Store:
        def replace_surface_message(self, index, message, **kwargs):
            assert index == 0 and message.content == "bounded"

        def flush(self):
            raise OSError("flush failed")

    committer = ToolMessageCommitter(messages, Store(), turn=1)
    with pytest.raises(OSError, match="flush failed"):
        committer.replace_result(0, original.model_copy(update={"content": "bounded"}),
                                 step=2, edit={"reason": "tool_result_budget"})
    assert messages[0] is original


def test_budget_event_records_file_used_by_the_preview(tmp_path):
    from contextlib import closing
    from pathlib import Path

    from box_agent.kernel.tool_messages import ToolMessageCommitter
    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.session_log import SessionLog

    original = Message(role="tool", tool_call_id="one", name="read_file", content="abcd" * 1_000)
    call = ToolCall(id="one", type="function", function=FunctionCall(name="read_file", arguments={}))
    messages = [Message(role="assistant", content="", tool_calls=[call]), original]
    storage = ToolResultStorage(tmp_path, aggregate_budget=1_000)
    with closing(SessionLog.create(tmp_path, session_id="edits", cwd=tmp_path)) as log:
        result = ToolMessageCommitter(messages, log, turn=1).apply_fresh_budget(
            storage, tools={}, session_id="edits", step=2,
        )
        edit = log.events[-1]["data"]["edit"]
        assert result.edits == {1: edit}
        assert edit["reason"] == "tool_result_budget"
        assert edit["originalChars"] == len(original.content)
        assert Path(edit["persistedPath"]).read_text() == original.content
        assert edit["persistedPath"] in messages[1].content
        assert log.history_messages()[1][1] == original


def test_reopened_search_batch_counts_protected_json_without_inferring_exemption_reason(tmp_path):
    from contextlib import closing
    import json

    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.session_log import SessionLog

    calls = [ToolCall(id=key, type="function", function=FunctionCall(
        name="web_search", arguments={"query": "revenue"},
    )) for key in ("protected", "ordinary")]
    content = json.dumps({"results": [{
        "title": "Source", "url": "https://example.org", "summary": "Revenue increased. " + "x" * 5_000,
        "reference_tag": "ref_web_test",
    }]}) + "\n\nStructured output externalized. Full JSON saved to: /tmp/example.json"
    messages = [Message(role="assistant", content="", tool_calls=calls)]
    for call in calls:
        messages.append(Message(role="tool", tool_call_id=call.id, name="web_search", content=content,
                                tool_result_budget_exempt=True if call.id == "protected" else None))
    with closing(SessionLog.create(tmp_path, session_id="search", cwd=tmp_path)) as log:
        log.append("turn/start", {"turn": 1})
        log.append_unlogged_messages(messages, turn=1, step=1)
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="search", cwd=tmp_path)) as log:
        restored = log.replay().messages
        storage = ToolResultStorage(tmp_path, aggregate_budget=6_000)
        budget = storage.enforce_fresh_budget(restored, tools={}, session_id="search")
        assert budget.original_chars == len(content) * 2
        assert budget.remaining_chars <= 6_000
        assert set(budget.edits) == {2}
        assert restored[1].content == content
        assert json.loads(restored[2].content)["refs"][0]["passage"] == "Revenue increased."


@pytest.mark.parametrize("original_available", [True, False])
def test_pending_search_draft_reuses_original_on_reopen(tmp_path, original_available):
    import json
    from contextlib import closing
    from pathlib import Path

    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.session_log import SessionLog

    storage = ToolResultStorage(tmp_path, default_result_limit=2_000, aggregate_budget=850)
    call = ToolCall(id="lookup", type="function", function=FunctionCall(name="web_search", arguments={"query": "sales"}))
    messages = [Message(role="assistant", content="", tool_calls=[call])]
    text = json.dumps({"results": [{
        "url": "https://example.org", "Content": "Original page. " * 500,
        "Snippet": " ".join(f"Sales reached {i} units." for i in range(160)),
    }]})
    process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id=call.id, tool_name="web_search", arguments=call.function.arguments,
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="search",
    ))
    draft = messages[1].content
    path = Path(json.loads(draft)["full_result_path"])
    assert path.name == "lookup-full.json"
    original = path.read_bytes()
    if not original_available:
        path.rename(path.with_suffix(".moved"))
    with closing(SessionLog.create(tmp_path, session_id="search", cwd=tmp_path)) as log:
        log.append("turn/start", {"turn": 1})
        log.append_unlogged_messages(messages, turn=1, step=1)
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="search", cwd=tmp_path)) as log:
        restored = log.replay().messages
        outcome = storage.enforce_fresh_budget(restored, tools={}, session_id="search")
        assert outcome.original_chars > 850
        if original_available:
            assert outcome.remaining_chars <= 850
            assert json.loads(restored[1].content)["full_result_path"] == str(path)
            assert path.read_bytes() == original
        else:
            assert not outcome.edits and restored[1].content == draft
            assert not path.exists()


@pytest.mark.parametrize("limit", [220, 420])
def test_dropped_summary_does_not_expose_denied_snippet_after_replay(tmp_path, monkeypatch, limit):
    import json
    from contextlib import closing
    from pathlib import Path

    from box_agent.kernel.tool_messages import ToolMessageCommitter
    from box_agent.schema import FunctionCall, ToolCall
    from box_agent.session_log import SessionLog

    monkeypatch.setattr("box_agent.tools.engine.results.batch_checks_enabled", lambda: limit == 220)
    storage = ToolResultStorage(tmp_path)
    calls = [ToolCall(id=f"s{i}", type="function", function=FunctionCall(
        name="web_search", arguments={"query": "Orion sales"},
    )) for i in range(8)]
    messages = [Message(role="assistant", content="", tool_calls=calls)]
    claim = "Orion sold 1,100 units."
    summary = ("The audit found no evidence that Orion sold 1,100 units in "
               + "the region of " * 40 + "Europe. " + "Further notes. " * 200)
    for call in calls:
        text = json.dumps({"results": [
            {"url": f"https://example.org/{call.id}/{i}", "Summary": summary, "Extra": "x" * 650,
             "Snippet": claim if i % 2 else [{"Text": claim}, {"Text": "Separate fact: 23 stores."}]}
            for i in range(10)
        ]})
        process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=call.id, tool_name="web_search", arguments=call.function.arguments,
            result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
            result_storage=storage, session_id="search", step=14,
        ))
    with closing(SessionLog.create(tmp_path, session_id="search", cwd=tmp_path)) as log:
        result = ToolMessageCommitter(messages, log, turn=1).apply_fresh_budget(
            storage, tools={}, session_id="search", step=15,
        )
        assert result.original_chars > 50_000 >= result.remaining_chars
        assert result.edits
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="search", cwd=tmp_path)) as log:
        restored = log.replay().messages
        assert restored == messages
        assert len(restored) == 9
        for message in restored[1:]:
            assert "1,100" not in message.content
            assert "23 stores" in message.content
            payload = json.loads(message.content)
            if "full_result_path" in payload:
                assert len(payload["refs"]) == 10
                assert "[same as summary]" not in message.content
                saved = json.loads(Path(payload["full_result_path"]).read_text())
                assert saved["results"][0]["Summary"] == summary
                assert saved["results"][1]["Snippet"] == claim
            else:
                assert len(payload["results"]) == 10 and "ExcerptNotice" in payload
