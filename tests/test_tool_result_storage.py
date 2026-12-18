import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from box_agent.schema import Message
from box_agent.tool_result_storage import (
    DEFAULT_MAX_RESULT_SIZE_CHARS,
    DEFAULT_TOOL_RESULTS_BUDGET_CHARS,
    ToolResultStorage,
    generate_preview,
    is_persisted_output,
)
from box_agent.tools.base import Tool
from box_agent.tools.file.read_tool import ReadTool


class _Tool(Tool):
    @property
    def name(self) -> str:
        return "bash"


def _message(content, tool_call_id="call-1", name="bash") -> Message:
    return Message(
        role="tool",
        content=content,
        tool_call_id=tool_call_id,
        name=name,
    )


def test_default_budget_floors_are_20k_per_result_and_50k_per_fresh_batch() -> None:
    assert DEFAULT_MAX_RESULT_SIZE_CHARS == 20_000
    assert DEFAULT_TOOL_RESULTS_BUDGET_CHARS == 50_000


def test_generate_preview_keeps_head_and_tail_when_middle_is_omitted() -> None:
    content = "HEAD_FACT\n" + "x" * 3_000 + "\nTAIL_FACT"
    preview, has_more = generate_preview(content)

    assert preview.startswith("HEAD_FACT")
    assert preview.endswith("TAIL_FACT")
    assert "middle omitted from preview" in preview
    assert len(preview) <= 2_000
    assert has_more is True


def test_generate_preview_uses_exact_limit_for_one_long_line() -> None:
    content = "H" + "x" * 3_000 + "T"
    preview, has_more = generate_preview(content)

    assert len(preview) == 2_000
    assert preview.startswith("H")
    assert preview.endswith("T")
    assert has_more is True


def test_context_limit_scales_default_budgets_but_not_explicit_overrides(
    tmp_path: Path,
) -> None:
    contextual = ToolResultStorage(tmp_path / "contextual")
    contextual.set_context_token_limit(374_400)

    assert contextual.default_result_limit == 93_600
    assert contextual.aggregate_budget == 187_200

    explicit = ToolResultStorage(
        tmp_path / "explicit",
        default_result_limit=12_345,
        aggregate_budget=54_321,
    )
    explicit.set_context_token_limit(374_400)

    assert explicit.default_result_limit == 12_345
    assert explicit.aggregate_budget == 54_321


def test_immediate_large_results_with_reused_id_keep_their_own_files(tmp_path: Path) -> None:
    storage = ToolResultStorage(tmp_path, default_result_limit=10)
    original = _message("HEAD_FACT\n" + "x" * 2_500 + "\nTAIL_FACT")

    first = storage.process_message(original, tool=_Tool(), session_id="session-a")
    path = tmp_path / "session-a" / "tool-results" / "call-1.txt"
    assert path.read_text(encoding="utf-8") == original.content
    assert first.content.startswith("<persisted-output>\n")
    assert str(path) in first.content
    assert "HEAD_FACT" in first.content
    assert "TAIL_FACT" in first.content
    assert "middle omitted from preview" in first.content

    new_payload = _message("a different payload for the same id")
    second = storage.process_message(new_payload, tool=_Tool(), session_id="session-a")
    second_path = Path(second.content.split("Full output saved to: ", 1)[1].splitlines()[0])
    assert second_path != path
    assert second_path.read_text(encoding="utf-8") == new_payload.content
    assert path.read_text(encoding="utf-8") == original.content
    assert new_payload.content in second.content
    assert "HEAD_FACT" not in second.content


def test_long_call_id_can_publish_with_only_the_final_filename_budget(tmp_path, monkeypatch):
    call_id = "call-" + "a" * 120
    destination = tmp_path / "session" / "tool-results" / f"{call_id}.txt"
    original_open = Path.open

    def limited_open(path, *args, **kwargs):
        if len(str(path)) > len(str(destination)):
            raise OSError("path exceeds the filesystem limit")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", limited_open)
    storage = ToolResultStorage(tmp_path, default_result_limit=1)
    receipt = storage.process_message(_message("complete output", call_id), tool=None, session_id="session")
    assert str(destination) in receipt.content
    assert destination.read_text(encoding="utf-8") == "complete output"
    assert list(destination.parent.iterdir()) == [destination]


def test_complete_tool_payload_is_persisted_instead_of_bounded_host_view(
    tmp_path: Path,
) -> None:
    storage = ToolResultStorage(tmp_path, default_result_limit=10)
    bounded = _message("bounded host preview")
    complete = "complete beginning\n" + "x" * 2_500 + "\ncomplete end"

    result = storage.process_message(
        bounded,
        tool=_Tool(),
        session_id="session-a",
        persistence_content=complete,
    )

    path = tmp_path / "session-a" / "tool-results" / "call-1.txt"
    assert path.read_text(encoding="utf-8") == complete
    assert result.content.startswith("<persisted-output>")
    assert "Tool-bounded output" in result.content
    assert "bounded host preview" in result.content
    assert "complete beginning" not in result.content


def test_processed_model_context_is_not_persisted_or_reprocessed(
    tmp_path: Path,
) -> None:
    storage = ToolResultStorage(
        tmp_path,
        default_result_limit=5,
        aggregate_budget=5,
    )
    processed = _message("compact semantic context", tool_call_id="semantic-1")

    immediate = storage.process_message(
        processed,
        tool=_Tool(),
        session_id="session-a",
        content_already_processed=True,
    )
    messages = [Message.model_validate_json(immediate.model_dump_json())]
    aggregate = storage.enforce_fresh_budget(
        messages,
        tools={"bash": _Tool()},
        session_id="session-a",
    )

    assert immediate.content == processed.content
    assert aggregate.fresh_count == 0
    assert aggregate.original_chars == aggregate.remaining_chars == len(processed.content)
    assert messages[0].content == "compact semantic context"
    assert not (tmp_path / "session-a" / "tool-results").exists()


def test_text_block_array_is_json_but_non_text_blocks_are_preserved(tmp_path: Path) -> None:
    storage = ToolResultStorage(tmp_path, default_result_limit=5)
    text_blocks = _message([{"type": "text", "text": "large text"}])
    persisted = storage.process_message(text_blocks, tool=_Tool(), session_id="s")
    path = tmp_path / "s" / "tool-results" / "call-1.json"
    assert json.loads(path.read_text(encoding="utf-8")) == text_blocks.content
    assert "<persisted-output>" in persisted.content

    image = _message(
        [{"type": "image", "source": {"type": "base64", "data": "x" * 100}}],
        tool_call_id="call-image",
    )
    assert storage.process_message(image, tool=_Tool(), session_id="s") is image
    assert not (tmp_path / "s" / "tool-results" / "call-image.json").exists()


def test_read_is_infinite_and_empty_output_gets_marker(tmp_path: Path) -> None:
    storage = ToolResultStorage(tmp_path, default_result_limit=5)
    read = ReadTool(workspace_dir=str(tmp_path))
    large = _message("x" * 1_000, name="read_file")
    empty = _message("  \n", tool_call_id="empty")

    assert storage.process_message(large, tool=read, session_id="s") is large
    assert storage.process_message(empty, tool=_Tool()).content == "(Bash completed with no output)"


def test_unlimited_read_pages_still_bound_failure_diagnostics(tmp_path: Path) -> None:
    storage = ToolResultStorage(tmp_path)
    read = ReadTool(workspace_dir=str(tmp_path))
    diagnostic = _message("Error: first\n" + "x" * 30_000 + "\nlast", name="read_file")

    diagnostic.tool_result_budget_exempt = False
    result = storage.process_message(diagnostic, tool=read, session_id="s")

    assert is_persisted_output(result.content)
    assert "Error: first" in result.content and "last" in result.content
    assert len(result.content) < 4_000
    assert (tmp_path / "s" / "tool-results" / "call-1.txt").read_text(encoding="utf-8") == diagnostic.content


def test_persistence_failure_keeps_original(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    storage = ToolResultStorage(blocker, default_result_limit=5)
    original = _message("x" * 100)

    assert storage.process_message(original, tool=_Tool(), session_id="s") is original


def test_fresh_budget_persists_largest_results_and_preserves_sent_history(tmp_path: Path) -> None:
    storage = ToolResultStorage(
        tmp_path,
        default_result_limit=1_000,
        aggregate_budget=1_000,
    )
    messages = [
        _message("a" * 600, "a"),
        _message("b" * 500, "b"),
        _message("c" * 400, "c"),
    ]
    tools = {"bash": _Tool()}

    first = storage.enforce_fresh_budget(messages, tools=tools, session_id="s")
    assert first.fresh_count == 3
    assert first.persisted_count >= 2
    assert first.remaining_chars == sum(len(str(message.content)) for message in messages)
    assert first.remaining_chars <= storage.aggregate_budget
    assert "<persisted-output>" in messages[0].content
    assert "<persisted-output>" in messages[1].content
    assert "Preview (head + tail" in messages[0].content
    assert "Preview (head + tail" in messages[1].content

    sent = tuple(message.model_dump_json() for message in messages)
    for index, edit in first.edits.items():
        assert edit["originalChars"] == (600, 500, 400)[index]
        assert edit["reason"] == "tool_result_budget"
        assert Path(edit["persistedPath"]).read_text() == "abc"[index] * edit["originalChars"]
        assert edit["persistedPath"] in messages[index].content
    assert len(first.edits) == first.persisted_count
    assert len(list((tmp_path / "s" / "tool-results").iterdir())) == first.persisted_count

    messages.append(Message(role="assistant", content="received"))
    messages.append(_message("another call using a" * 100, "a"))
    second = storage.enforce_fresh_budget(messages, tools=tools, session_id="s")
    assert second.fresh_count == 1
    assert second.persisted_count == 1
    assert second.edits[4]["persistedPath"] != first.edits[0]["persistedPath"]
    assert "another call using a" in messages[-1].content
    assert tuple(message.model_dump_json() for message in messages[:3]) == sent


def test_default_aggregate_budget_counts_actual_persisted_wrappers(tmp_path: Path) -> None:
    storage = ToolResultStorage(tmp_path)
    messages = [
        _message("x" * 1_000, f"call-{index}")
        for index in range(100)
    ]

    outcome = storage.enforce_fresh_budget(
        messages,
        tools={"bash": _Tool()},
        session_id="batch",
    )

    actual_chars = sum(len(str(message.content)) for message in messages)
    assert outcome.remaining_chars == actual_chars
    assert actual_chars <= DEFAULT_TOOL_RESULTS_BUDGET_CHARS
    assert outcome.persisted_count > 0


def test_aggregate_receipt_keeps_tail_fact_for_next_model_step(tmp_path: Path) -> None:
    storage = ToolResultStorage(
        tmp_path,
        default_result_limit=100_000,
        aggregate_budget=20_000,
    )
    messages = [
        _message(
            f"HEAD_{label}\n" + "x" * 15_000 + f"\nTAIL_FACT_{label}",
            f"call-{label}",
        )
        for label in ("A", "B")
    ]

    outcome = storage.enforce_fresh_budget(
        messages,
        tools={"bash": _Tool()},
        session_id="semantic-batch",
    )

    assert outcome.persisted_count >= 1
    for label, message in zip(("A", "B"), messages):
        if "<persisted-output>" not in str(message.content):
            continue
        assert f"HEAD_{label}" in message.content
        assert f"TAIL_FACT_{label}" in message.content


def test_empty_session_ids_use_isolated_storage_namespaces(tmp_path: Path) -> None:
    first_storage = ToolResultStorage(tmp_path, default_result_limit=5)
    second_storage = ToolResultStorage(tmp_path, default_result_limit=5)

    first = first_storage.process_message(_message("first payload"), tool=_Tool())
    second = second_storage.process_message(_message("second payload"), tool=_Tool())

    first_path = Path(str(first.content).split("Full output saved to: ", 1)[1].splitlines()[0])
    second_path = Path(str(second.content).split("Full output saved to: ", 1)[1].splitlines()[0])
    assert first_path != second_path
    assert first_path.read_text(encoding="utf-8") == "first payload"
    assert second_path.read_text(encoding="utf-8") == "second payload"


def test_receipt_from_an_older_log_is_not_persisted_again(tmp_path: Path) -> None:
    storage = ToolResultStorage(tmp_path, aggregate_budget=500)
    messages = [_message("fact " * 1_000)]
    storage.enforce_fresh_budget(messages, tools={"bash": _Tool()}, session_id="s")
    receipt = messages[0].content
    assert is_persisted_output(receipt) and is_persisted_output("Error: " + receipt)
    assert not is_persisted_output("fact " * 1_000)
    assert not is_persisted_output([{"type": "text", "text": receipt}])

    # Older logs carry only the receipt text, without today's budget markers.
    reopened = [_message(receipt)]
    outcome = ToolResultStorage(tmp_path, aggregate_budget=100).enforce_fresh_budget(
        reopened, tools={"bash": _Tool()}, session_id="s",
    )
    assert outcome.persisted_count == 0
    assert outcome.original_chars == outcome.remaining_chars == len(receipt)
    assert reopened[0].content == receipt


def test_reopened_failure_receipt_shrinks_without_rewriting_the_file_or_submitted_history(tmp_path):
    storage = ToolResultStorage(tmp_path, aggregate_budget=3_000)
    message = _message("HEAD\n" + "x" * 7_000 + "\nTAIL\n\nError: exit code 7")
    message.tool_result_budget_exempt = False
    original = storage.process_message(message, tool=_Tool(), session_id="s", persistence_content="full log")
    path = tmp_path / "s" / "tool-results" / "call-1.txt"
    assert str(path) in original.content
    submitted = Message.model_validate_json(original.model_dump_json())
    submitted._tool_result_submitted = True
    messages = [submitted, Message.model_validate_json(original.model_dump_json())]

    outcome = ToolResultStorage(tmp_path, aggregate_budget=3_000).enforce_fresh_budget(messages, tools={})

    assert outcome.fresh_count == 1 and outcome.remaining_chars == len(messages[1].content) <= 3_000
    assert messages[0].content == original.content
    assert "HEAD" in messages[1].content and "TAIL" in messages[1].content and "exit code 7" in messages[1].content
    assert outcome.edits[1]["persistedPath"] == str(path)
    assert str(path) in messages[1].content and path.read_text() == "full log"
    assert list(tmp_path.rglob("*.txt")) == [path]


@pytest.mark.parametrize("already_bounded", [True, False])
def test_failed_batch_without_storage_keeps_diagnostics_and_never_claims_a_path(tmp_path, already_bounded):
    root = tmp_path / "not-a-directory"
    root.write_text("blocked")
    storage = ToolResultStorage(root, aggregate_budget=5_000)
    messages = []
    for i in range(2):
        message = _message(f"HEAD-{i}\n" + "x" * 6_000 + f"\nTAIL-{i}\n\nError: exit code 7", str(i))
        message.tool_result_budget_exempt = False
        messages.append(storage.process_message(
            message, tool=_Tool(), persistence_content="full" if already_bounded else None,
        ))
    outcome = storage.enforce_fresh_budget(messages, tools={})
    assert all("persistedPath" not in edit for edit in outcome.edits.values())
    assert sum(len(m.content) for m in messages) <= storage.aggregate_budget
    for i, message in enumerate(messages):
        assert "Full output unavailable" in message.content and "Full output saved to:" not in message.content
        assert f"HEAD-{i}" in message.content and f"TAIL-{i}" in message.content and "exit code 7" in message.content


def test_literal_storage_tag_in_raw_output_does_not_exempt_it_from_the_budget(tmp_path):
    storage = ToolResultStorage(tmp_path, aggregate_budget=1_000)
    raw = "<persisted-output> raw transcript " + "x" * 5_000
    messages = [_message(raw)]
    outcome = storage.enforce_fresh_budget(messages, tools={})
    assert outcome.persisted_count == 1
    assert Path(outcome.edits[0]["persistedPath"]).read_text() == raw


def test_explicit_session_collision_never_points_at_stale_content(tmp_path: Path) -> None:
    first_storage = ToolResultStorage(tmp_path, default_result_limit=5)
    second_storage = ToolResultStorage(tmp_path, default_result_limit=5)
    first_storage.process_message(
        _message("first payload"),
        tool=_Tool(),
        session_id="shared",
    )

    second = second_storage.process_message(
        _message("second payload"),
        tool=_Tool(),
        session_id="shared",
    )

    second_path = Path(str(second.content).split("Full output saved to: ", 1)[1].splitlines()[0])
    assert second_path.name.startswith("call-1-")
    assert second_path.read_text(encoding="utf-8") == "second payload"


def test_concurrent_reuse_of_a_call_id_shares_only_complete_identical_files(tmp_path: Path) -> None:
    storage = ToolResultStorage(tmp_path, default_result_limit=1)
    prefix = "保存\r\n" * 4_000
    payloads = (prefix, prefix + "more", prefix + "more", prefix)

    def save(payload: str) -> Path:
        result = storage.process_message(_message(payload), tool=None, session_id="shared")
        return Path(result.content.split("Full output saved to: ", 1)[1].splitlines()[0])

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        paths = list(pool.map(save, payloads))

    assert [path.read_bytes() for path in paths] == [text.encode("utf-8") for text in payloads]
    assert paths[0] == paths[3] and paths[1] == paths[2]
    assert len(set(paths)) == 2


def test_persisted_receipt_references_complete_file_on_volumes_without_hard_links(
    tmp_path: Path, monkeypatch,
) -> None:
    def unavailable(*args):
        raise OSError("hard links unsupported on this volume")

    monkeypatch.setattr(Path, "hardlink_to", unavailable)
    storage = ToolResultStorage(tmp_path, default_result_limit=1)
    message = _message("preserve this file")
    receipt = storage.process_message(message, tool=None, session_id="s")
    path = Path(receipt.content.split("Full output saved to: ", 1)[1].splitlines()[0])
    assert path.read_text() == message.content


def test_aggregate_budget_persists_read_results_when_batch_exceeds_limit(
    tmp_path: Path,
) -> None:
    storage = ToolResultStorage(tmp_path, aggregate_budget=500)
    messages = [_message("x" * 10_000, "read-1", "read_file")]

    outcome = storage.enforce_fresh_budget(
        messages,
        tools={"read_file": ReadTool(workspace_dir=str(tmp_path))},
        session_id="s",
    )

    assert outcome.fresh_count == 1
    assert outcome.persisted_count == 1
    assert outcome.remaining_chars <= storage.aggregate_budget
    assert "<persisted-output>" in messages[0].content
    assert "Preview (head + tail" in messages[0].content
    assert "original path" in messages[0].content
    assert "smaller offset/limit" in messages[0].content
    assert (
        tmp_path / "s" / "tool-results" / "read-1.txt"
    ).read_text(encoding="utf-8") == "x" * 10_000


def test_resume_budgets_only_unsent_results_across_a_user_injection(tmp_path: Path) -> None:
    storage = ToolResultStorage(tmp_path, aggregate_budget=500)
    historical = _message("historical" * 1_000, "old")
    unsent = _message("still pending" * 1_000, "old")
    messages = [
        historical, Message(role="assistant", content="calling again"), unsent,
        Message(role="user", content="one more thing"),
    ]
    storage.initialize_history(messages)

    outcome = storage.enforce_fresh_budget(messages, tools={"bash": _Tool()}, session_id="s")

    assert outcome.fresh_count == outcome.persisted_count == 1
    assert set(outcome.edits) == {2}
    assert messages[0] is historical
    assert "still pending" in messages[2].content
    assert messages[-1].content == "one more thing"

    # A retry before the next assistant response sees the same stored receipt.
    retry = ToolResultStorage(tmp_path, aggregate_budget=500)
    retry.initialize_history(messages)
    assert retry.enforce_fresh_budget(messages, tools={}).persisted_count == 0
    assert Path(outcome.edits[2]["persistedPath"]).read_text() == unsent.content


@pytest.mark.parametrize("submitted", [False, True])
def test_local_reply_preserves_pending_batch_and_submission_boundary(tmp_path, submitted):
    from box_agent.injections import InjectionKind, MessageInjection
    from box_agent.input_preparation import prepare_user_input
    from box_agent.session_projection import mark_submitted_tool_results

    results = [_message("x" * 16_000, f"call-{i}") for i in range(4)]
    messages = [Message(role="assistant", content="Read the accepted inputs."), *results]
    facts, _ = prepare_user_input("blocked phrase", tmp_path, local_reply="Local refusal")
    MessageInjection(InjectionKind.USER_SUPPLEMENT, "blocked phrase", input_facts=facts).apply(messages)
    if submitted:
        mark_submitted_tool_results(reversed(messages))
        assert all(message._tool_result_submitted for message in results)
    storage = ToolResultStorage(tmp_path, aggregate_budget=50_000)
    outcome = storage.enforce_fresh_budget(messages, tools={"bash": _Tool()}, session_id="pending")
    if submitted:
        assert outcome.fresh_count == outcome.persisted_count == 0
        assert outcome.original_chars == outcome.remaining_chars == 0
        assert messages[1:5] == results
    else:
        assert outcome.fresh_count == 4
        assert outcome.persisted_count >= 1
        assert outcome.remaining_chars <= 50_000
        for index, edit in outcome.edits.items():
            assert Path(edit["persistedPath"]).read_text() == results[index - 1].content
    # Equal wording alone never turns a real model response into a local reply.
    messages.append(Message(role="assistant", content="Local refusal"))
    assert storage.enforce_fresh_budget(messages, tools={}).fresh_count == 0


def test_tiny_search_budget_preserves_all_signed_urls_and_reports_overage(tmp_path, caplog):
    rows = [{"title": f"Result {i}", "url": f"https://example.org/{i}?sig=" + "x" * 700,
             "reference_tag": f"ref_web_{i}", "snippet": "text " * 1000} for i in range(3)]
    original = json.dumps({"results": rows})
    messages = [_message(original, "search", "web_search")]
    storage = ToolResultStorage(tmp_path, aggregate_budget=500)
    with caplog.at_level("INFO", logger="box_agent.tool_result_storage"):
        budget = storage.enforce_fresh_budget(messages, tools={})
    data = json.loads(messages[0].content)
    assert data["refs"] == [{k: v for k, v in row.items() if k != "snippet"} for row in rows]
    assert Path(data["full_result_path"]).read_text() == original
    assert 500 < budget.remaining_chars == len(messages[0].content) < len(original)
    assert "exceeds budget" in caplog.text
    assert not storage.enforce_fresh_budget(messages, tools={}).edits


def test_failed_search_write_leaves_original_and_allows_other_tools_to_shrink(tmp_path, monkeypatch):
    import box_agent.tool_result_storage as storage_module

    save = storage_module._save_result_text

    def fail_search(path, text, **kwargs):
        if path.name == "search.txt":
            raise OSError("search write failed")
        return save(path, text, **kwargs)

    monkeypatch.setattr(storage_module, "_save_result_text", fail_search)
    storage = ToolResultStorage(tmp_path, aggregate_budget=6_000)
    search = _message(json.dumps({"results": [{"url": "https://example.org", "snippet": "x" * 5_000}]}),
                      "search", "web_search")
    messages = [search, _message("y" * 4_000)]
    budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert budget.remaining_chars <= 6_000
    assert messages[0] is search
    assert set(budget.edits) == {1}
    assert is_persisted_output(messages[1].content)


@pytest.mark.parametrize("content", ["not JSON", '{"results":[]}', '{"results":[{"title":"no url"}]}'])
def test_unstructured_search_uses_normal_budget_receipt(tmp_path, content):
    messages = [_message(content + " " * 4_000, name="web_search")]
    storage = ToolResultStorage(tmp_path, aggregate_budget=500)
    storage.enforce_fresh_budget(messages, tools={})
    assert is_persisted_output(messages[0].content)


def test_last_search_write_failure_redistributes_budget_to_saved_search(tmp_path, monkeypatch):
    import box_agent.tool_result_storage as storage_module

    save = storage_module._save_result_text

    def fail_last(path, text, **kwargs):
        if path.name == "last.txt":
            raise OSError("write failed")
        return save(path, text, **kwargs)

    monkeypatch.setattr(storage_module, "_save_result_text", fail_last)
    storage = ToolResultStorage(tmp_path, aggregate_budget=7_000)
    content = json.dumps({"results": [{
        "url": "https://example.org", "snippet": " ".join(f"Reported figure {n}." for n in range(250)),
    }]})
    messages = [_message(content, key, "web_search") for key in ("first", "last")]
    outcome = storage.enforce_fresh_budget(messages, tools={})
    assert messages[1].content == content
    assert set(outcome.edits) == {0}
    assert outcome.remaining_chars == sum(len(m.content) for m in messages) <= 7_000
    assert Path(json.loads(messages[0].content)["full_result_path"]).read_text() == content


def test_unbound_search_array_on_replay_does_not_invent_positional_citations(tmp_path):
    content = json.dumps([{"Url": "https://example.org", "Snippet": "Background. " * 500}])
    messages = [_message(content, "legacy", "web_search")]
    ToolResultStorage(tmp_path, aggregate_budget=500).enforce_fresh_budget(messages, tools={})
    preview = json.loads(messages[0].content)
    assert preview["refs"][0]["url"] == "https://example.org"
    assert "reference_tag" not in preview["refs"][0]
    assert "Cite" not in preview["notice"]


@pytest.mark.parametrize("foreign", [True, False])
def test_unavailable_search_original_does_not_redirect_to_an_excerpt_or_another_session(tmp_path, foreign):
    from box_agent.tools.web_search_runtime import _compact_web_search_model_content

    path = tmp_path / ("other" if foreign else "s") / "tool-results" / "search-full.json"
    if foreign:
        path.parent.mkdir(parents=True)
        path.write_text("unrelated")
    data = {"results": [{"Url": "https://example.org", "Snippet": "text " * 800, "Content": "x" * 500}]}
    excerpt = _compact_web_search_model_content(json.dumps(data), save_full=lambda _: path)
    messages = [_message(excerpt, "search", "web_search"), _message("z" * 3_000)]
    storage = ToolResultStorage(tmp_path, aggregate_budget=len(excerpt) + 500)
    budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert set(budget.edits) == {1}
    assert messages[0].content == excerpt
    assert not (tmp_path / "s" / "tool-results" / "search.txt").exists()
