from __future__ import annotations

import json
import hashlib
import errno
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import acp_eval.case_runner as case_runner_module
import acp_eval.lifecycle as lifecycle_module
import acp_eval.resources as resources_module
from acp_eval.resources import InsufficientDiskSpace, MetadataReserve
from acp_eval.case_runner import CaseConfig, run_case


REQUIRED_ATTEMPT_ENTRIES = {
    "acp-stdin.raw",
    "acp-stdout.raw",
    "agent",
    "artifacts.json",
    "assistant.txt",
    "completeness.json",
    "files-after.json",
    "files-before.json",
    "manifest.json",
    "process.jsonl",
    "protocol.jsonl",
    "run.json",
    "stderr.log",
    "workspace",
}


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_bytes().split(b"\n") if line]


def make_fake_repo(root: Path, mode: str) -> Path:
    package = root / "box_agent" / "acp"
    package.mkdir(parents=True)
    (root / "box_agent" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    fake_path = Path(__file__).with_name("fake_acp.py").resolve()
    (package / "server.py").write_text(
        "import runpy, sys\n"
        f"sys.argv = [{str(fake_path)!r}, {mode!r}]\n"
        f"runpy.run_path({str(fake_path)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    return root


def make_config(tmp_path: Path, mode: str, timeout: float = 2.0) -> CaseConfig:
    repo_root = make_fake_repo(tmp_path / "repo", mode)
    evaluation_dir = tmp_path / "outputs" / "evaluation"
    evaluation_dir.mkdir(parents=True)
    (evaluation_dir / "manifest.json").write_text(
        json.dumps({"schema_version": "box-agent-acp-eval/v1", "run_id": "run-test"}),
        encoding="utf-8",
    )
    dataset_root = tmp_path / "dataset"
    source = dataset_root / "input_files" / mode / "payload.txt"
    source.parent.mkdir(parents=True)
    source.write_text("input body\n", encoding="utf-8")
    return CaseConfig(
        repo_root=repo_root,
        evaluation_dir=evaluation_dir,
        dataset_root=dataset_root,
        timeout_seconds=timeout,
        python_executable=sys.executable,
    )


def run_mode(tmp_path: Path, mode: str, timeout: float = 2.0):
    config = make_config(tmp_path, mode, timeout)
    record = {
        "id": mode,
        "query": f"execute {mode}",
        "domain": "test",
        "input_files": [f"input_files/{mode}/payload.txt"],
    }
    result = run_case(record, config)
    attempts = list(
        (config.evaluation_dir / "cases" / mode / "attempts").glob("attempt-*")
    )
    assert len(attempts) == 1
    return result, attempts[0], config, record


def test_low_disk_does_not_create_attempt_or_start_acp(tmp_path, monkeypatch):
    from types import SimpleNamespace
    config = make_config(tmp_path, "normal")
    monkeypatch.setattr(resources_module, "disk_usage", lambda _: SimpleNamespace(free=0))
    calls = []
    monkeypatch.setattr(case_runner_module, "_run_process", lambda *args: calls.append(args))
    with pytest.raises(InsufficientDiskSpace):
        run_case({"id": "low-disk", "query": "test", "input_files": []}, config)
    assert calls == []
    assert not (config.evaluation_dir / "cases").exists()


def test_process_log_failure_at_shutdown_keeps_exit_and_incomplete_metadata(tmp_path, monkeypatch):
    original = lifecycle_module.append_jsonl
    def fail_at_shutdown(path, event):
        if event["event"] == "process.stop_requested":
            raise OSError(errno.ENOSPC, "process log full")
        return original(path, event)
    monkeypatch.setattr(lifecycle_module, "append_jsonl", fail_at_shutdown)
    result, attempt, _, _ = run_mode(tmp_path, "normal")
    assert result.process_exit_code is not None
    assert result.completeness_status != "complete"
    assert result.infrastructure_error["errno"] == errno.ENOSPC
    assert read_json(attempt / "run.json")["infrastructure_error"]["errno"] == errno.ENOSPC
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"
    assert read_json(attempt / "completeness.json")["status"] != "complete"


def test_initial_process_log_failure_does_not_launch_agent(tmp_path, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "cannot capture lifecycle")
    monkeypatch.setattr(lifecycle_module, "append_jsonl", full)
    calls = []
    monkeypatch.setattr(case_runner_module, "_run_process", lambda *args: calls.append(args))
    result, attempt, _, _ = run_mode(tmp_path, "normal")
    assert calls == []
    assert result.acp_status == "error"
    assert result.completeness_status != "complete"
    assert read_json(attempt / "run.json")["infrastructure_error"]["errno"] == errno.ENOSPC


def test_reserved_space_is_released_after_bulk_failure_before_terminal_json(tmp_path, monkeypatch):
    released = []
    original_release = MetadataReserve.release
    original_write = case_runner_module.atomic_write_json
    original_snapshot = case_runner_module.write_snapshot

    def release(self):
        original_release(self)
        released.append(True)

    def write(path, data):
        terminal = path.name in {"run.json", "completeness.json"} or (
            path.name == "manifest.json" and data.get("finished_at"))
        if terminal and not released:
            raise OSError(errno.ENOSPC, "space is still reserved")
        return original_write(path, data)

    def snapshot(workspace, path):
        if path.name == "files-after.json":
            assert not released
            raise OSError(errno.ENOSPC, "bulk snapshot full")
        return original_snapshot(workspace, path)

    monkeypatch.setattr(MetadataReserve, "release", release)
    monkeypatch.setattr(case_runner_module, "atomic_write_json", write)
    monkeypatch.setattr(case_runner_module, "write_snapshot", snapshot)
    result, attempt, _, _ = run_mode(tmp_path, "normal")
    assert result.completeness_status != "complete"
    assert read_json(attempt / "run.json")["infrastructure_error"]["errno"] == errno.ENOSPC
    assert read_json(attempt / "manifest.json")["finished_at"]
    assert read_json(attempt / "completeness.json")["status"] != "complete"


@pytest.mark.parametrize("stop_reason, run_status, expected", [
    ("cancelled", "cancelled", "cancelled"),
    ("end_turn", "waiting_for_user", "incomplete"),
    ("end_turn", "error", "error"),
])
def test_response_status_for_unfinished_turns(stop_reason, run_status, expected):
    result = {"stopReason": stop_reason, "_meta": {"runStatus": run_status, "completed": False}}
    assert case_runner_module._response_status({"result": result}) == expected


@pytest.mark.parametrize("mode, statuses, completeness", [
    ("multi-turn", ["completed"] * 3, "complete"),
    ("multi-turn-error", ["completed", "error"], "complete"),
    ("multi-turn-timeout", ["completed", "timeout"], "complete"),
    ("multi-turn-wrong-id", ["completed"] * 3, "corrupt"),
])
def test_follow_up_turns_share_session_and_preserve_each_result(tmp_path, mode, statuses, completeness):
    config = make_config(tmp_path, mode, timeout=0.5 if mode.endswith("timeout") else 2.0)
    result = run_case({
        "id": mode, "query": "analyze", "input_files": [],
        "prompt_meta": {"selected_skill_names": ["analysis"]},
        "follow_up_turns": [
            {"query": "make slides", "prompt_meta": {"selected_skill_names": ["slides"]}},
            {"query": "return to analysis"},
        ],
    }, config)
    attempt = next((config.evaluation_dir / "cases" / mode / "attempts").iterdir())
    turns = json.loads((attempt / "turns.json").read_text())
    assert [t["status"] for t in turns] == statuses
    assert result.acp_status == statuses[-1]
    assert result.completeness_status == completeness
    sent = [row["message"] for row in read_jsonl(attempt / "protocol.jsonl") if row["direction"] == "sent"]
    assert sum(m.get("method") == "session/new" for m in sent) == 1
    prompts = [m for m in sent if m.get("method") == "session/prompt"]
    assert [m["id"] for m in prompts] == list(range(3, 3 + len(statuses)))
    assert [m["params"]["_meta"]["turnId"] for m in prompts] == [
        f"eval-acp-{mode}-turn-{i}" for i in range(1, 1 + len(statuses))]
    assert prompts[1]["params"]["_meta"]["selectedSkillNames"] == ["slides"]
    if len(prompts) == 3:
        assert "selectedSkillNames" not in prompts[2]["params"]["_meta"]
    assert turns[0]["assistant_text"] == "answer-1"
    assert turns[0]["token_usage"]["promptTokens"] == 10
    assert [f["path"] for f in read_json(attempt / "files-after-turn-1.json")["files"]] == ["turn-1.txt"]
    assert read_json(attempt / "run.json")["turns"] == turns


@pytest.mark.parametrize("turns", [None, {}, ["text"], [{}], [{"query": " "}],
    [{"query": "ok", "session_meta": {}}],
    [{"query": "ok", "prompt_meta": {"turnId": "spoof"}}],
    [{"query": "ok", "prompt_meta": {"selected_skill_names": "bad"}}],
])
def test_follow_up_turn_metadata_rejects_invalid_or_runner_owned_fields(turns):
    from acp_eval.models import CaseMetadata
    with pytest.raises(ValueError):
        CaseMetadata.from_record({"follow_up_turns": turns})


@pytest.mark.parametrize("mode", ["normal", "malformed"])
def test_isolated_profile_traces_are_captured_after_process_exit(tmp_path, monkeypatch, mode):
    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    result, attempt, _, _ = run_mode(tmp_path, mode)
    source = profile / "log" / "acp-eval" / attempt.name
    files = list(source.glob("*.jsonl"))
    assert files
    assert all((attempt / "agent" / path.name).read_bytes() == path.read_bytes() for path in files)
    assert result.completeness_status == ("complete" if mode == "normal" else "corrupt")


def test_trace_copy_failure_keeps_attempt_incomplete(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    def fail_copy(*args):
        raise OSError("synthetic trace copy failure")
    monkeypatch.setattr(case_runner_module, "_capture_profile_traces", fail_copy)
    result, attempt, _, _ = run_mode(tmp_path, "normal")
    assert result.completeness_status != "complete"
    assert "finalization_error:agent-trace" in read_json(attempt / "completeness.json")["issues"]


def test_trace_capture_excludes_unrelated_profile_logs(tmp_path):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / "trace.jsonl").write_text("{}\n")
    (source / "config.yaml").write_text("private")
    case_runner_module._capture_profile_traces(source, destination)
    assert [p.name for p in destination.iterdir()] == ["trace.jsonl"]


def test_relative_profile_cannot_redirect_trace_capture(tmp_path):
    with pytest.raises(ValueError, match="absolute"):
        case_runner_module._trace_directory(tmp_path, {"BOX_AGENT_HOME": "relative"})


def test_repeated_case_uses_the_server_session_id_for_each_attempt(tmp_path):
    session_ids = []
    for directory in ("first", "second"):
        _, attempt, _, _ = run_mode(tmp_path / directory, "normal")
        protocol = read_jsonl(attempt / "protocol.jsonl")
        created = next(row["message"]["result"]["sessionId"] for row in protocol
                       if row["direction"] == "received" and row["message"].get("id") == 2)
        assert read_json(attempt / "run.json")["session_id"] == created
        session_ids.append(created)
    assert session_ids[0] != session_ids[1]


def test_explicit_case_metadata_reaches_acp_without_granting_permissions(tmp_path: Path) -> None:
    config = make_config(tmp_path, "normal")
    external = str(tmp_path / "explicit-reference")
    record = {
        "id": "normal",
        "query": "execute normal",
        "input_files": [],
        "session_meta": {"deep_think": True},
        "prompt_meta": {
            "auto_approve_plan": True,
            "selected_skill_names": ["sn-ppt-web"],
        },
        "session_allowed_directories": [external],
    }

    result = run_case(record, config)

    attempt = next((config.evaluation_dir / "cases/normal/attempts").iterdir())
    sent = [entry["message"] for entry in read_jsonl(attempt / "protocol.jsonl")
            if entry["direction"] == "sent"]
    session = next(message["params"] for message in sent
                   if message.get("method") == "session/new")
    prompt = next(message["params"] for message in sent
                  if message.get("method") == "session/prompt")
    assert session["_meta"]["deepThink"] is True
    assert session["_meta"]["permissionMode"] == "default"
    assert session["_meta"]["filesystemPolicy"]["allowedDirectories"] == [external]
    assert session["_meta"]["filesystemPolicy"]["filesystemScope"] == "session_workspace"
    assert prompt["_meta"]["autoApprovePlan"] is True
    assert prompt["_meta"]["selectedSkillNames"] == ["sn-ppt-web"]
    assert prompt["_meta"]["turnId"] == "eval-acp-normal-turn-1"
    assert prompt["prompt"] == [{"type": "text", "text": record["query"]}]
    assert next(message for message in sent if message.get("id") == 81)["result"] == {
        "outcome": {"outcome": "cancelled"}
    }
    assert result.acp_status == "completed"
    assert read_json(config.evaluation_dir / "cases/normal/input.json") == record


def test_input_attachments_reach_acp_with_original_bytes_and_session_scoped_paths(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path, "normal")
    source = config.dataset_root / "input_files" / "上传 文档.md"
    payload = "# 原始附件\n\n保留中文与空格。\n".encode("utf-8")
    source.write_bytes(payload)
    record = {
        "id": "normal",
        "query": "本地部署开源工具，把 Markdown 转成 PDF",
        "input_files": [str(source.relative_to(config.dataset_root))],
    }

    result = run_case(record, config)

    attempt = next((config.evaluation_dir / "cases/normal/attempts").iterdir())
    staged = attempt / "workspace" / source.name
    sent = [entry["message"] for entry in read_jsonl(attempt / "protocol.jsonl")
            if entry["direction"] == "sent"]
    prompt = next(message["params"] for message in sent
                  if message.get("method") == "session/prompt")
    session = next(message["params"] for message in sent
                   if message.get("method") == "session/new")
    assert prompt["prompt"][0] == {"type": "text", "text": record["query"]}
    links = [block for block in prompt["prompt"] if block["type"] == "resource_link"]
    assert links == [{
        "type": "resource_link", "name": source.name,
        "uri": staged.resolve().as_uri(), "mimeType": "text/markdown", "size": len(payload),
    }]
    attachment_text = "\n".join(block.get("text", "") for block in prompt["prompt"][1:])
    assert str(staged.resolve()) in attachment_text
    assert str(source.resolve()) not in attachment_text
    assert staged.read_bytes() == source.read_bytes() == payload
    before = read_json(attempt / "files-before.json")
    assert before["files"][0]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert session["_meta"]["filesystemPolicy"]["allowedDirectories"] == []
    assert session["_meta"]["filesystemPolicy"]["filesystemScope"] == "session_workspace"
    assert result.acp_status == "completed"


def test_absent_case_metadata_keeps_acp_defaults(tmp_path: Path) -> None:
    _, attempt, _, _ = run_mode(tmp_path, "normal")
    sent = [entry["message"] for entry in read_jsonl(attempt / "protocol.jsonl")
            if entry["direction"] == "sent"]
    session = next(message["params"] for message in sent
                   if message.get("method") == "session/new")
    prompt = next(message["params"] for message in sent
                  if message.get("method") == "session/prompt")
    assert set(session["_meta"]) == {
        "title", "permissionMode", "filesystemPolicy"
    }
    assert session["cwd"] == str((attempt / "workspace").resolve())
    assert session["_meta"]["filesystemPolicy"]["allowedDirectories"] == []
    assert prompt["_meta"] == {"title": "acp", "turnId": "eval-acp-normal-turn-1"}
    assert sent[0]["params"]["clientCapabilities"] == {
        "_meta": {"boxAgentDisplayUpdates": {"version": 1}},
    }


def test_effect_evaluation_runs_after_original_attempt_is_terminal(
    monkeypatch, tmp_path: Path
) -> None:
    config = make_config(tmp_path, "normal")
    config = CaseConfig(
        repo_root=config.repo_root,
        evaluation_dir=config.evaluation_dir,
        dataset_root=config.dataset_root,
        timeout_seconds=config.timeout_seconds,
        python_executable=config.python_executable,
        effect_eval_url="http://127.0.0.1:8766",
    )
    record = {
        "id": "normal",
        "query": "execute normal",
        "input_files": ["input_files/normal/payload.txt"],
    }
    observed: dict[str, object] = {}

    def fake_evaluate(attempt: Path, received_record, received_config) -> None:
        observed["manifest"] = read_json(attempt / "manifest.json")["status"]
        observed["completeness"] = read_json(attempt / "completeness.json")["status"]
        observed["record"] = received_record
        observed["url"] = received_config.service_url

    monkeypatch.setattr(case_runner_module, "evaluate_attempt", fake_evaluate)
    result = run_case(record, config)

    assert observed == {
        "manifest": "finished",
        "completeness": "complete",
        "record": record,
        "url": "http://127.0.0.1:8766",
    }
    assert result.acp_status == "completed"
    assert result.completeness_status == "complete"


def test_effect_evaluation_failure_cannot_change_case_result(
    monkeypatch, tmp_path: Path
) -> None:
    config = make_config(tmp_path, "normal")
    config = CaseConfig(
        repo_root=config.repo_root,
        evaluation_dir=config.evaluation_dir,
        dataset_root=config.dataset_root,
        timeout_seconds=config.timeout_seconds,
        python_executable=config.python_executable,
        effect_eval_url="http://127.0.0.1:8766",
    )
    monkeypatch.setattr(
        case_runner_module,
        "evaluate_attempt",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("write failed")),
    )

    result = run_case(
        {
            "id": "normal",
            "query": "execute normal",
            "input_files": ["input_files/normal/payload.txt"],
        },
        config,
    )

    assert result.acp_status == "completed"
    assert result.completeness_status == "complete"


def test_normal_case_writes_self_contained_complete_attempt(tmp_path: Path) -> None:
    result, attempt, config, record = run_mode(tmp_path, "normal")

    assert {path.name for path in attempt.iterdir()} == REQUIRED_ATTEMPT_ENTRIES
    case_dir = config.evaluation_dir / "cases" / "normal"
    assert read_json(case_dir / "input.json") == record
    assert (attempt / "workspace" / "payload.txt").read_text() == "input body\n"
    assert (attempt / "workspace" / "output" / "answer.txt").read_text() == (
        "artifact body\n"
    )

    protocol = read_jsonl(attempt / "protocol.jsonl")
    sent = [entry["message"] for entry in protocol if entry["direction"] == "sent"]
    received = [
        entry["message"] for entry in protocol if entry["direction"] == "received"
    ]
    assert [message.get("method") for message in sent[:3]] == [
        "initialize",
        "session/new",
        "session/prompt",
    ]
    assert sent[3] == {
        "jsonrpc": "2.0",
        "id": 81,
        "result": {"outcome": {"outcome": "cancelled"}},
    }
    assert (attempt / "acp-stdin.raw").read_bytes() == b"".join(
        json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        for message in sent
    )
    assert (attempt / "acp-stdout.raw").read_bytes() == b"".join(
        json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        for message in received
    )

    trace_files = list((attempt / "agent").glob("*.jsonl"))
    session_new = next(message for message in received if message.get("id") == 2)
    upstream_id = session_new["result"]["sessionId"]
    assert [path.name for path in trace_files] == [f"{upstream_id}.jsonl"]
    trace = read_jsonl(trace_files[0])
    assert trace[0]["session_id"] == upstream_id
    assert trace[0]["acp_session_id"] == upstream_id
    assert not list(config.repo_root.rglob(f"{upstream_id}.jsonl"))

    before = read_json(attempt / "files-before.json")
    after = read_json(attempt / "files-after.json")
    assert [item["path"] for item in before["files"]] == ["payload.txt"]
    assert [item["path"] for item in after["files"]] == [
        "output/answer.txt",
        "payload.txt",
    ]
    artifacts = read_json(attempt / "artifacts.json")
    assert artifacts["artifact_events"][0]["exists"] is True
    assert artifacts["final_files"][0]["path"] == "output/answer.txt"
    assert (attempt / "assistant.txt").read_text(encoding="utf-8") == "hello world"
    run_document = read_json(attempt / "run.json")
    assert run_document["session_id"] == upstream_id
    assert run_document["acp_session_id"] == upstream_id
    assert run_document["turn_id"] == "eval-acp-normal-turn-1"
    assert run_document["permission_request_count"] == 1
    assert run_document["token_usage"] == {
        "promptTokens": 10,
        "completionTokens": 2,
        "totalTokens": 12,
    }
    assert run_document["assistant_text_length"] == 11
    completeness_status = read_json(attempt / "completeness.json")["status"]
    assert completeness_status == "complete"
    assert run_document["completeness_status"] == completeness_status
    assert result.completeness_status == completeness_status
    assert read_json(attempt / "manifest.json")["status"] == "finished"
    assert result.acp_status == "completed"

    prompt = next(message for message in sent if message.get("method") == "session/prompt")
    assert prompt["params"]["sessionId"] == upstream_id
    updates = [
        message for message in received if message.get("method") == "session/update"
    ]
    assert updates
    assert {message["params"]["sessionId"] for message in updates} == {
        upstream_id
    }
    final_response = next(message for message in received if message.get("id") == 3)
    assert final_response["result"]["_meta"]["usage"]["sessionId"] == (
        upstream_id
    )


def test_selected_model_is_bound_on_the_acp_session(tmp_path: Path) -> None:
    config = replace(
        make_config(tmp_path, "normal"),
        model="sn-deepseek-v4-pro",
        model_max_tokens=100000,
    )
    record = {
        "id": "normal",
        "query": "execute normal",
        "input_files": ["input_files/normal/payload.txt"],
    }

    result = run_case(record, config)

    attempt = next(
        (config.evaluation_dir / "cases/normal/attempts").glob("attempt-*")
    )
    sent = [
        entry["message"]
        for entry in read_jsonl(attempt / "protocol.jsonl")
        if entry["direction"] == "sent"
    ]
    session_new = next(
        message for message in sent if message.get("method") == "session/new"
    )
    assert session_new["params"]["_meta"]["llmBinding"] == {
        "source": "builtin",
        "model": "sn-deepseek-v4-pro",
        "maxTokens": 100000,
    }
    assert session_new["params"]["_meta"]["enableBuiltinModelRouting"] is True
    assert result.acp_status == "completed"


def test_auto_model_binding_is_resolved_per_task_before_acp_session(tmp_path: Path) -> None:
    candidates = [
        {
            "model": "sn-sensenova-6-8-flash-lite",
            "tags": ["general", "fast"],
            "abilityLevel": 1,
            "maxTokens": 63999,
        },
        {
            "model": "sn-deepseek-v4-pro",
            "tags": ["presentation", "analysis"],
            "abilityLevel": 3,
            "maxTokens": 100000,
        },
    ]
    config = replace(
        make_config(tmp_path, "normal"),
        model_binding={
            "source": "builtin",
            "model": "sn-sensenova-6-8-flash-lite",
            "evaluationMode": "auto",
            "autoRouting": {"models": candidates},
        },
    )
    record = {
        "id": "normal",
        "query": "请生成一份项目汇报 PPT",
        "input_files": ["input_files/normal/payload.txt"],
    }

    result = run_case(record, config)

    attempt = next(
        (config.evaluation_dir / "cases/normal/attempts").glob("attempt-*")
    )
    sent = [
        entry["message"]
        for entry in read_jsonl(attempt / "protocol.jsonl")
        if entry["direction"] == "sent"
    ]
    session_new = next(
        message for message in sent if message.get("method") == "session/new"
    )
    binding = session_new["params"]["_meta"]["llmBinding"]
    assert binding["model"] == "sn-deepseek-v4-pro"
    assert binding["maxTokens"] == 100000
    assert binding["autoRouting"] == {"models": candidates}
    assert "evaluationMode" not in binding
    assert result.acp_status == "completed"


def test_malformed_frame_remains_in_raw_and_marks_attempt_corrupt(tmp_path: Path) -> None:
    result, attempt, _, _ = run_mode(tmp_path, "malformed")

    assert b'{"method": broken}\n' in (attempt / "acp-stdout.raw").read_bytes()
    assert all(
        entry["message"] != {"method": "broken"}
        for entry in read_jsonl(attempt / "protocol.jsonl")
    )
    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "corrupt"
    assert completeness["parse_errors"][0]["raw_size"] == len(b'{"method": broken}\n')
    assert result.completeness_status == "corrupt"


def test_timeout_records_cancel_shutdown_and_terminal_stream_events(tmp_path: Path, monkeypatch) -> None:
    wait = AsyncMock(wraps=lifecycle_module._wait_for_exit)
    monkeypatch.setattr(lifecycle_module, "_wait_for_exit", wait)
    result, attempt, _, _ = run_mode(tmp_path, "timeout", timeout=0.5)
    assert [call.args[1] for call in wait.await_args_list] == [2.0, 1.0]

    protocol = read_jsonl(attempt / "protocol.jsonl")
    assert any(
        entry["direction"] == "sent"
        and entry["message"].get("method") == "session/cancel"
        for entry in protocol
    )
    process_events = read_jsonl(attempt / "process.jsonl")
    names = [event["event"] for event in process_events]
    assert "attempt.timeout" in names
    assert "process.exited" in names
    assert {event.get("stream") for event in process_events if event["event"] == "stream.eof"} == {
        "stdout",
        "stderr",
    }
    assert result.acp_status == "timeout"
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"
    assert read_json(attempt / "run.json")["timeout_details"] == {
        "source": "evaluation_deadline", "phase": "prompt", "timeout_seconds": 0.5,
    }
    run = read_json(attempt / "run.json")
    assert run["response_metadata"] is None
    assert run["turn_id"] == "eval-acp-timeout-turn-1"
    assert run["turn_id_source"] == "request"
    completeness = read_json(attempt / "completeness.json")
    assert not any("identity_mismatch" in issue for issue in completeness["issues"])
    assert run["completeness_status"] == completeness["status"]


def test_attempt_deadline_also_bounds_blocked_stdin_writes(tmp_path, monkeypatch):
    import asyncio
    cancelled = []

    async def blocked_send(*_):
        try:
            await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(case_runner_module, "_send", blocked_send)
    started = time.monotonic()
    result, attempt, _, _ = run_mode(tmp_path, "normal", timeout=0.05)
    assert time.monotonic() - started < 2
    assert cancelled == [True]
    assert result.acp_status == "timeout"
    assert read_json(attempt / "run.json")["timeout_details"]["phase"] == "initialize"


def test_timeout_shutdown_does_not_wait_forever_to_send_cancel(tmp_path, monkeypatch):
    import asyncio
    original_send = case_runner_module._send

    async def send(process, recorder, message):
        if message.get("method") == "session/cancel":
            await asyncio.Event().wait()
        await original_send(process, recorder, message)

    monkeypatch.setattr(case_runner_module, "_send", send)
    started = time.monotonic()
    result, attempt, _, _ = run_mode(tmp_path, "timeout", timeout=0.5)
    assert time.monotonic() - started < 5
    assert result.acp_status == "timeout"
    assert any(row["event"] == "cancel.not_sent" and row["reason"] == "send-timeout"
               for row in read_jsonl(attempt / "process.jsonl"))


def test_slow_drip_without_newline_uses_one_absolute_attempt_deadline(
    tmp_path: Path,
) -> None:
    result, attempt, _, _ = run_mode(tmp_path, "slow-drip", timeout=0.15)

    # The attempt deadline must fire promptly even though the child takes 1.5s to exit.
    events = {row["event"]: row["monotonic_ns"] for row in read_jsonl(attempt / "process.jsonl")}
    assert events["attempt.timeout"] - events["attempt.started"] < 1_200_000_000
    assert result.process_exit_code == 0
    assert "signal.sent" not in events
    assert result.acp_status == "timeout"
    raw = (attempt / "acp-stdout.raw").read_bytes()
    assert raw.endswith(b"{")
    assert b"\n" not in raw.rsplit(b"\n", 1)[-1]
    assert read_json(attempt / "completeness.json")["status"] == "corrupt"


@pytest.mark.parametrize("mode,phase", [
    ("initialize-timeout", "initialize"), ("new-session-timeout", "session_new"),
])
def test_startup_timeout_records_phase_without_cancelling_unknown_session(tmp_path, mode, phase):
    result, attempt, _, _ = run_mode(tmp_path, mode, timeout=0.5)
    assert result.acp_status == "timeout"
    assert read_json(attempt / "run.json")["timeout_details"]["phase"] == phase
    assert not any(row["message"].get("method") == "session/cancel"
                   for row in read_jsonl(attempt / "protocol.jsonl"))


def test_completion_arriving_after_deadline_does_not_replace_timeout(tmp_path):
    result, attempt, _, _ = run_mode(tmp_path, "late-completion", timeout=0.5)
    assert result.acp_status == "timeout"
    run = read_json(attempt / "run.json")
    assert run["response_metadata"]["completed"] is True
    assert run["timeout_details"]["source"] == "evaluation_deadline"


def test_trailing_stderr_is_drained_and_classified(tmp_path: Path) -> None:
    result, attempt, _, _ = run_mode(tmp_path, "trailing-stderr")

    assert (attempt / "stderr.log").read_text(encoding="utf-8") == (
        "2026-08-21T12:00:00Z [WARNING] trailing diagnostic\n"
    )
    assert result.stderr_counts == {"error": 0, "timeout": 0, "warning": 1}
    assert read_json(attempt / "run.json")["stderr_counts"]["warning"] == 1


def test_missing_agent_trace_marks_collection_incomplete(tmp_path: Path) -> None:
    result, attempt, _, _ = run_mode(tmp_path, "missing-trace")

    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "incomplete"
    assert "agent_trace_missing" in completeness["issues"]
    assert result.acp_status == "completed"
    assert result.completeness_status == "incomplete"


def test_large_stdout_frame_does_not_deadlock_or_exceed_reader_limit(tmp_path: Path) -> None:
    result, attempt, _, _ = run_mode(tmp_path, "large-frame")

    assert result.acp_status == "completed"
    assert len((attempt / "assistant.txt").read_text(encoding="utf-8")) == 5 * 1024 * 1024
    assert (attempt / "acp-stdout.raw").stat().st_size > 5 * 1024 * 1024
    assert read_json(attempt / "completeness.json")["status"] == "complete"


def test_descendant_inheriting_pipes_is_killed_without_hanging_stream_finalization(
    tmp_path: Path,
) -> None:
    started = time.monotonic()

    result, attempt, _, _ = run_mode(tmp_path, "descendant-pipes")

    elapsed = time.monotonic() - started
    events = read_jsonl(attempt / "process.jsonl")
    assert elapsed < 3.0  # Includes the 2s exit grace, but must beat the descendant's 3s sleep.
    assert any(
        event["event"] == "signal.sent"
        and event.get("target") == "process_group"
        and event.get("signal") == "SIGKILL"
        for event in events
    )
    assert result.acp_status == "completed"
    assert result.completeness_status == "complete"


@pytest.mark.asyncio
async def test_forced_stream_finalization_records_cancelled_stream_error(
    tmp_path: Path,
) -> None:
    stream = case_runner_module.asyncio.StreamReader()
    protocol = case_runner_module.ProtocolRecorder(
        tmp_path,
        wall_clock=lambda: case_runner_module.datetime.now(
            case_runner_module.timezone.utc
        ),
        monotonic_ns=lambda: 1,
    )
    state = case_runner_module._AttemptState()
    recorder = case_runner_module.ProcessRecorder(tmp_path / "process.jsonl")
    stdout_reader = case_runner_module._ACPStdoutReader(stream, protocol)
    task = case_runner_module.asyncio.create_task(
        case_runner_module._drain_stdout(
            stdout_reader,
            case_runner_module.ACPAccumulator(),
            recorder,
            state,
        )
    )

    await case_runner_module._finish_stream_tasks(
        [task],
        2_147_483_647,
        recorder,
        state,
    )

    events = read_jsonl(tmp_path / "process.jsonl")
    assert events[-1]["event"] == "stream.error"
    assert events[-1]["stream"] == "stdout"
    assert events[-1]["cancelled"] is True
    assert state.collection_error is True


@pytest.mark.parametrize(
    ("mode", "expected_issue"),
    [
        ("invalid-trace", "agent_trace_invalid"),
        ("empty-trace", "agent_trace_invalid"),
        ("raw-mismatch", "raw_stdout_protocol_mismatch"),
    ],
)
def test_post_write_validation_detects_corrupt_evidence(
    tmp_path: Path,
    mode: str,
    expected_issue: str,
) -> None:
    result, attempt, _, _ = run_mode(tmp_path, mode)

    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "corrupt"
    assert expected_issue in completeness["issues"]
    assert result.completeness_status == "corrupt"


def test_valid_unicode_separators_preserve_protocol_and_trace_integrity(tmp_path: Path) -> None:
    result, attempt, _, _ = run_mode(tmp_path, "unicode-separators")

    assert result.acp_status == "completed"
    assert result.completeness_status == "complete"
    assert read_json(attempt / "completeness.json")["issues"] == []
    assert (attempt / "assistant.txt").read_text() == "first\u0085second\u2028third\u2029last world"
    trace = read_jsonl(next((attempt / "agent").glob("*.jsonl")))
    assert trace[0]["text"] == "first\u0085second\u2028third\u2029last"
    protocol = read_jsonl(attempt / "protocol.jsonl")
    received = [entry["message"] for entry in protocol if entry["direction"] == "received"]
    assert read_jsonl(attempt / "acp-stdout.raw") == received


def test_process_events_preserve_unicode_separators_inside_json_strings(tmp_path: Path) -> None:
    event = {"event": "stream.error", "error": "first\u0085second\u2028third\u2029last"}
    path = tmp_path / "process.jsonl"
    path.write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")

    assert case_runner_module._process_events(path) == [event]


def test_post_write_validation_detects_truncated_protocol_jsonl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_build_inventory = case_runner_module.build_artifact_inventory

    def truncate_after_inventory(protocol_path: Path, workspace: Path):
        inventory = original_build_inventory(protocol_path, workspace)
        protocol_path.write_bytes(b'{"truncated":')
        return inventory

    monkeypatch.setattr(
        case_runner_module,
        "build_artifact_inventory",
        truncate_after_inventory,
    )

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "corrupt"
    assert "protocol_jsonl_invalid" in completeness["issues"]
    assert result.completeness_status == "corrupt"


def test_post_write_validation_detects_snapshot_hash_corruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_write_snapshot = case_runner_module.write_snapshot

    def corrupt_after_snapshot(root: Path, destination: Path):
        records = original_write_snapshot(root, destination)
        if destination.name == "files-after.json":
            document = read_json(destination)
            document["files"][0]["sha256"] = "0" * 64
            destination.write_text(json.dumps(document), encoding="utf-8")
        return records

    monkeypatch.setattr(case_runner_module, "write_snapshot", corrupt_after_snapshot)

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "corrupt"
    assert "snapshot_hash_mismatch:output/answer.txt" in completeness["issues"]
    assert result.completeness_status == "corrupt"


def test_post_write_validation_detects_run_identity_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_atomic_write_json = case_runner_module.atomic_write_json

    def corrupt_run_identity(path: Path, payload: dict[str, Any]) -> None:
        document = dict(payload)
        if path.name == "run.json":
            document["attempt_id"] = "attempt-wrong"
        original_atomic_write_json(path, document)

    monkeypatch.setattr(case_runner_module, "atomic_write_json", corrupt_run_identity)

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "corrupt"
    assert "identity_mismatch:run.json:attempt_id" in completeness["issues"]
    assert result.completeness_status == "corrupt"


@pytest.mark.parametrize(
    ("mode", "expected_issue"),
    [
        (
            "mismatch-upstream-session",
            "identity_mismatch:protocol:upstream_session_id",
        ),
        (
            "mismatch-update-session",
            "identity_mismatch:protocol:update_acp_session_id",
        ),
        (
            "mismatch-trace-session",
            "identity_mismatch:agent_trace:session_id",
        ),
        (
            "mismatch-trace-acp-session",
            "identity_mismatch:agent_trace:acp_session_id",
        ),
    ],
)
def test_dual_session_identity_mismatches_are_reported_precisely(
    tmp_path: Path,
    mode: str,
    expected_issue: str,
) -> None:
    result, attempt, _, _ = run_mode(tmp_path, mode)

    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "corrupt"
    assert expected_issue in completeness["issues"]
    assert result.completeness_status == "corrupt"


@pytest.mark.parametrize("document_name", ["manifest.json", "run.json"])
def test_final_validation_detects_invalid_identity_document_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    document_name: str,
) -> None:
    original_atomic_write_json = case_runner_module.atomic_write_json

    def corrupt_final_document(path: Path, payload: dict[str, Any]) -> None:
        is_final_manifest = (
            document_name == "manifest.json"
            and path.name == document_name
            and payload.get("status") in {"finished", "incomplete"}
        )
        is_final_run = (
            document_name == "run.json"
            and path.name == document_name
            and payload.get("completeness_status") == "complete"
        )
        if is_final_manifest or is_final_run:
            path.write_bytes(b'{"truncated":')
            return
        original_atomic_write_json(path, payload)

    monkeypatch.setattr(case_runner_module, "atomic_write_json", corrupt_final_document)

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "corrupt"
    assert f"invalid_json:{document_name}" in completeness["issues"]
    assert result.completeness_status == "corrupt"
    if document_name == "manifest.json":
        assert read_json(attempt / "run.json")["completeness_status"] == "corrupt"


@pytest.mark.parametrize(
    ("field_name", "bad_value", "expected_issue"),
    [
        (
            "attempt_id",
            "attempt-final-write-corruption",
            "identity_mismatch:run.json:attempt_id",
        ),
        (
            "session_id",
            "session-wrong",
            "identity_mismatch:run.json:session_id",
        ),
        (
            "acp_session_id",
            "sess-wrong",
            "identity_mismatch:run.json:acp_session_id",
        ),
        (
            "turn_id",
            "turn-wrong",
            "identity_mismatch:run.json:turn_id",
        ),
    ],
)
def test_final_validation_detects_final_run_identity_corruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field_name: str,
    bad_value: str,
    expected_issue: str,
) -> None:
    original_atomic_write_json = case_runner_module.atomic_write_json

    def corrupt_final_run(path: Path, payload: dict[str, Any]) -> None:
        document = dict(payload)
        if path.name == "run.json" and payload.get("completeness_status") == "complete":
            document[field_name] = bad_value
        original_atomic_write_json(path, document)

    monkeypatch.setattr(case_runner_module, "atomic_write_json", corrupt_final_run)

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    completeness = read_json(attempt / "completeness.json")
    assert completeness["status"] == "corrupt"
    assert expected_issue in completeness["issues"]
    assert result.completeness_status == "corrupt"


def test_acp_orchestration_error_forces_manifest_incomplete(tmp_path: Path) -> None:
    result, attempt, _, _ = run_mode(tmp_path, "initialize-error")

    assert result.acp_status == "error"
    assert "ACP initialize failed" in read_json(attempt / "run.json")["error"]
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"


def test_final_snapshot_failure_finishes_with_incomplete_manifest_and_terminal_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_write_snapshot = case_runner_module.write_snapshot

    def fail_final_snapshot(root: Path, destination: Path):
        if destination.name == "files-after.json":
            raise OSError("injected final snapshot failure")
        return original_write_snapshot(root, destination)

    monkeypatch.setattr(case_runner_module, "write_snapshot", fail_final_snapshot)

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    events = read_jsonl(attempt / "process.jsonl")
    assert any(
        event["event"] == "attempt.error"
        and event.get("terminal") is True
        and event.get("stage") == "files-after"
        for event in events
    )
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"
    assert read_json(attempt / "completeness.json")["status"] == "incomplete"
    assert result.completeness_status == "incomplete"


def test_final_manifest_write_failure_retries_as_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_atomic_write_json = case_runner_module.atomic_write_json
    manifest_writes = 0

    def fail_first_final_manifest(path: Path, payload: dict[str, Any]) -> None:
        nonlocal manifest_writes
        if path.name == "manifest.json":
            manifest_writes += 1
            if manifest_writes == 2:
                raise OSError("injected final manifest write failure")
        original_atomic_write_json(path, payload)

    monkeypatch.setattr(
        case_runner_module,
        "atomic_write_json",
        fail_first_final_manifest,
    )

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    events = read_jsonl(attempt / "process.jsonl")
    assert any(
        event["event"] == "attempt.error"
        and event.get("stage") == "manifest-final"
        and event.get("terminal") is True
        for event in events
    )
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"
    assert read_json(attempt / "completeness.json")["status"] == "incomplete"
    assert read_json(attempt / "run.json")["completeness_status"] == "incomplete"
    assert result.completeness_status == "incomplete"


def test_final_run_write_failure_forces_incomplete_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_atomic_write_json = case_runner_module.atomic_write_json
    run_writes = 0

    def fail_first_final_run(path: Path, payload: dict[str, Any]) -> None:
        nonlocal run_writes
        if path.name == "run.json":
            run_writes += 1
            if run_writes == 1:
                raise OSError("injected final run write failure")
        original_atomic_write_json(path, payload)

    monkeypatch.setattr(
        case_runner_module,
        "atomic_write_json",
        fail_first_final_run,
    )

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    events = read_jsonl(attempt / "process.jsonl")
    assert any(
        event["event"] == "attempt.error"
        and event.get("stage") == "run-final"
        and event.get("terminal") is True
        for event in events
    )
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"
    assert read_json(attempt / "completeness.json")["status"] == "incomplete"
    assert read_json(attempt / "run.json")["completeness_status"] == "incomplete"
    assert result.completeness_status == "incomplete"


def test_completeness_write_failure_retries_with_incomplete_final_documents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_atomic_write_json = case_runner_module.atomic_write_json
    completeness_writes = 0

    def fail_first_completeness(path: Path, payload: dict[str, Any]) -> None:
        nonlocal completeness_writes
        if path.name == "completeness.json":
            completeness_writes += 1
            if completeness_writes == 1:
                raise OSError("injected completeness write failure")
        original_atomic_write_json(path, payload)

    monkeypatch.setattr(
        case_runner_module,
        "atomic_write_json",
        fail_first_completeness,
    )

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    events = read_jsonl(attempt / "process.jsonl")
    assert any(
        event["event"] == "attempt.error"
        and event.get("stage") == "completeness-write"
        and event.get("terminal") is True
        for event in events
    )
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"
    assert read_json(attempt / "run.json")["completeness_status"] == "incomplete"
    assert read_json(attempt / "completeness.json")["status"] == "incomplete"
    assert result.completeness_status == "incomplete"


def test_final_validation_failure_forces_incomplete_identity_documents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_completeness = case_runner_module._completeness

    def fail_final_validation(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("validate_final_documents") is True:
            raise OSError("injected final validation failure")
        return original_completeness(*args, **kwargs)

    monkeypatch.setattr(
        case_runner_module,
        "_completeness",
        fail_final_validation,
    )

    result, attempt, _, _ = run_mode(tmp_path, "normal")

    events = read_jsonl(attempt / "process.jsonl")
    assert any(
        event["event"] == "attempt.error"
        and event.get("stage") == "final-completeness-validation"
        and event.get("terminal") is True
        for event in events
    )
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"
    assert read_json(attempt / "run.json")["completeness_status"] == "incomplete"
    assert read_json(attempt / "completeness.json")["status"] == "incomplete"
    assert result.completeness_status == "incomplete"


def test_subprocess_start_failure_writes_terminal_event_and_incomplete_manifest(
    tmp_path: Path,
) -> None:
    config = make_config(tmp_path, "normal")
    config = CaseConfig(
        repo_root=config.repo_root,
        evaluation_dir=config.evaluation_dir,
        dataset_root=config.dataset_root,
        timeout_seconds=config.timeout_seconds,
        python_executable=str(tmp_path / "missing-python"),
    )
    record = {
        "id": "normal",
        "query": "execute normal",
        "input_files": ["input_files/normal/payload.txt"],
    }

    result = run_case(record, config)

    [attempt] = list(
        (config.evaluation_dir / "cases" / "normal" / "attempts").glob("attempt-*")
    )
    events = read_jsonl(attempt / "process.jsonl")
    assert events[-1]["event"] == "attempt.error"
    assert events[-1]["terminal"] is True
    assert read_json(attempt / "manifest.json")["status"] == "incomplete"
    assert read_json(attempt / "completeness.json")["status"] == "incomplete"
    assert result.acp_status == "error"


def test_model_metadata_and_staged_attachments_reach_the_same_acp_session(tmp_path: Path) -> None:
    config = replace(make_config(tmp_path, "normal"), model="sn-model", model_max_tokens=4096)
    record = {
        "id": "normal", "query": "inspect the attached input", "input_files": ["input_files/normal/payload.txt"],
        "session_meta": {"deep_think": True},
        "prompt_meta": {"selected_skill_names": ["analysis"]},
    }
    result = run_case(record, config)
    assert result.acp_status == "completed"
    attempt = next((config.evaluation_dir / "cases" / "normal" / "attempts").iterdir())
    sent = read_jsonl(attempt / "acp-stdin.raw")
    session = next(message["params"] for message in sent if message.get("method") == "session/new")
    prompt = next(message["params"] for message in sent if message.get("method") == "session/prompt")
    assert session["_meta"]["llmBinding"] == {"source": "builtin", "model": "sn-model", "maxTokens": 4096}
    assert session["_meta"]["deepThink"] is True
    assert session["_meta"]["permissionMode"] == "default"
    assert "workspace_layout" not in session["_meta"]
    assert prompt["_meta"]["selectedSkillNames"] == ["analysis"]
    attachment = next(block for block in prompt["prompt"] if block["type"] == "resource_link")
    staged = attempt / "workspace" / "payload.txt"
    assert attachment["uri"] == staged.resolve().as_uri()
    assert staged.read_bytes() == b"input body\n"


def test_session_mode_reaches_acp_and_rejects_unknown_modes(tmp_path: Path) -> None:
    from acp_eval.models import CaseMetadata

    config = make_config(tmp_path, "normal")
    record = {"id": "normal", "query": "execute normal", "input_files": [],
              "session_meta": {"session_mode": "code_agent"}}

    run_case(record, config)

    attempt = next((config.evaluation_dir / "cases/normal/attempts").iterdir())
    sent = [entry["message"] for entry in read_jsonl(attempt / "protocol.jsonl") if entry["direction"] == "sent"]
    session = next(message["params"] for message in sent if message.get("method") == "session/new")
    assert session["_meta"]["sessionMode"] == "code_agent"
    with pytest.raises(ValueError, match="session_mode"):
        CaseMetadata.from_record({"session_meta": {"session_mode": "ppt"}})


@pytest.mark.skipif(case_runner_module.shutil.which("git") is None, reason="git is not installed")
def test_workspace_setup_stages_a_git_baseline_with_dirty_user_work(tmp_path: Path) -> None:
    import subprocess

    config = make_config(tmp_path, "normal")
    for name, body in {"app.py": "x = 1\n", "NOTES.md": "draft\n"}.items():
        (config.dataset_root / name).write_text(body, encoding="utf-8")
    record = {"id": "normal", "query": "execute normal", "input_files": [],
              "workspace_setup": {"files": ["app.py"], "git_commit": True, "dirty_files": ["NOTES.md"]}}

    run_case(record, config)

    attempt = next((config.evaluation_dir / "cases/normal/attempts").iterdir())
    workspace = attempt / "workspace"
    status = subprocess.run(["git", "status", "--short"], cwd=workspace, capture_output=True, text=True, check=True)
    lines = status.stdout.splitlines()
    assert "?? NOTES.md" in lines  # uncommitted user work
    assert not any(line.endswith("app.py") for line in lines)  # committed baseline is clean
    committed = subprocess.run(["git", "ls-files"], cwd=workspace, capture_output=True, text=True, check=True)
    assert committed.stdout.split() == ["app.py"]
    sent = [entry["message"] for entry in read_jsonl(attempt / "protocol.jsonl") if entry["direction"] == "sent"]
    prompt = next(message["params"] for message in sent if message.get("method") == "session/prompt")
    # Project files are workspace state, not user attachments.
    assert prompt["prompt"] == [{"type": "text", "text": "execute normal"}]


@pytest.mark.parametrize("setup", [
    {"files": "app.py"},
    {"files": [], "git_commit": True},
    {"git_commit": "yes", "files": ["app.py"]},
    {"unknown": []},
])
def test_invalid_workspace_setup_is_rejected(setup) -> None:
    from acp_eval.models import WorkspaceSetup

    with pytest.raises(ValueError, match="workspace_setup"):
        WorkspaceSetup.from_record({"workspace_setup": setup})


def test_rooted_workspace_setup_keeps_nested_project_layout(tmp_path: Path) -> None:
    config = make_config(tmp_path, "normal")
    case_root = config.dataset_root / "case-nested"
    (case_root / "pkg").mkdir(parents=True)
    (case_root / "AGENTS.md").write_text("root rules\n", encoding="utf-8")
    (case_root / "pkg/AGENTS.md").write_text("pkg rules\n", encoding="utf-8")
    (case_root / "pkg/textutil.py").write_text("x = 1\n", encoding="utf-8")
    record = {"id": "normal", "query": "execute normal", "input_files": [],
              "workspace_setup": {"root": "case-nested",
                                  "files": ["AGENTS.md", "pkg/AGENTS.md", "pkg/textutil.py"]}}

    run_case(record, config)

    workspace = next((config.evaluation_dir / "cases/normal/attempts").iterdir()) / "workspace"
    assert (workspace / "AGENTS.md").read_text(encoding="utf-8") == "root rules\n"
    assert (workspace / "pkg/AGENTS.md").read_text(encoding="utf-8") == "pkg rules\n"
    assert (workspace / "pkg/textutil.py").is_file()


@pytest.mark.parametrize("setup", [
    {"root": "/abs", "files": ["a.py"]},
    {"root": "../escape", "files": ["a.py"]},
    {"root": "case", "files": ["../a.py"]},
])
def test_rooted_workspace_setup_cannot_escape_the_pack(setup) -> None:
    from acp_eval.models import WorkspaceSetup

    with pytest.raises(ValueError, match="workspace_setup"):
        WorkspaceSetup.from_record({"workspace_setup": setup})


@pytest.mark.parametrize('path', ['.git/hooks/pre-commit', '.GiT/config', '.git./config', 'pkg/.git/config'])
def test_rooted_setup_rejects_git_control_paths_before_copy(tmp_path, path):
    from acp_eval.models import WorkspaceSetup
    with pytest.raises(ValueError, match='Git control'):
        WorkspaceSetup.from_record({'workspace_setup': {'root': 'fixture', 'files': [path], 'git_commit': True}})


def test_setup_rejects_unsafe_dirty_phase_before_git_runs(tmp_path):
    from acp_eval.models import WorkspaceSetup
    from acp_eval.case_runner import _prepare_workspace
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    setup = WorkspaceSetup(root='fixture', files=('safe.txt',), dirty_files=('.git/config',), git_commit=True)
    with pytest.raises(ValueError, match='Git control'):
        _prepare_workspace(tmp_path, workspace, setup)
    assert list(workspace.iterdir()) == []
