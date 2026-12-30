"""Real 0.12.1 router/stdio and process restart, with deterministic local tools."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pytest

from tests.acp_host.probe import AcpHostProbe, RpcError


@pytest.mark.asyncio
async def test_hardlink_requires_selected_path_and_rejection_keeps_stdio_usable():
    repository = Path(__file__).resolve().parents[1]
    (repository / "workspace").mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="linked-", dir=repository / "workspace") as directory:
        await _check_selected_hardlink(repository, Path(directory))


async def _check_selected_hardlink(repository, tmp_path):
    workspace = tmp_path / "files"
    workspace.mkdir()
    other = tmp_path / "other.csv"
    other.write_text("TOKEN=LINK-42\nVALUE=42\n")
    selected = tmp_path / "selected.csv"
    selected.hardlink_to(other)

    def blocks(file):
        return [{"type": "text", "text": "fixture:file_inputs"},
                {"type": "resource_link", "uri": file.as_uri(), "name": file.name}]

    probe = AcpHostProbe(command=[sys.executable, "-m", "tests.desktop_runtime_fixture"],
                         cwd=repository, timeout_s=30,
                         env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(tmp_path),
                              "BOX_AGENT_DESKTOP_TEST_FILE_INPUTS": "1"})
    await probe.start()
    try:
        await probe.initialize()
        first = await probe.session_new(cwd=str(workspace), meta={"permissionMode": "default"})
        grants = {"attachment_file_grants": [str(selected.resolve())]}
        with pytest.raises(RpcError):
            await probe.session_prompt(first, blocks(other), meta={**grants, "turnId": "alias"})
        second = await probe.session_new(cwd=str(workspace), meta={"permissionMode": "default"})
        reply = await probe.session_prompt(second, "still available", meta={"turnId": "second"})
        assert reply["stopReason"] == "end_turn"
        await probe.session_prompt(first, blocks(selected), meta={**grants, "turnId": "selected"})
        events = [json.loads(line) for line in (tmp_path / "lifecycle.jsonl").read_text().splitlines()]
        reads = [event for event in events if event["event"] == "file_read_result"]
        assert reads[-1]["tokens"] == ["LINK-42"] and reads[-1]["sum"] == 42
        assert selected.samefile(other)
        assert not (workspace / selected.name).exists()
    finally:
        await probe.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("method, replay_meta, session_meta", [
    ("session/load", {}, None), ("session/resume", {}, None),
    ("session/resume", {"replayFromTurnId": "original-turn"}, None),
    ("session/resume", {}, {"scheduleTaskId": "task-a"}),
])
async def test_sdk_restart_restores_history_with_method_specific_replay(method, replay_meta, session_meta):
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / 'workspace'
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix='input-sdk-', dir=workspace) as directory:
        root = Path(directory)
        cwd = root / 'files'
        cwd.mkdir()
        file = cwd / '中文 空格.csv'
        file.write_text('TOKEN=SDK-719\nVALUE=719\n')
        def probe():
            return AcpHostProbe(command=[sys.executable, '-m', 'tests.desktop_runtime_fixture'], cwd=repository,
                env={'BOX_AGENT_DESKTOP_TEST_ROOT': str(root), 'BOX_AGENT_DESKTOP_TEST_FILE_INPUTS': '1'}, timeout_s=30)
        first = probe()
        await first.start()
        try:
            initialized = await first.initialize()
            assert initialized['agentCapabilities']['loadSession'] is True
            identifier = await first.session_new(cwd=str(cwd), meta=session_meta)
            earlier = await first.session_prompt(identifier, 'earlier turn', meta={'turnId': 'earlier-turn'})
            original = await first.session_prompt(identifier, [{'type': 'text', 'text': 'fixture:file_inputs'},
                {'type': 'resource_link', 'uri': file.as_uri(), 'name': file.name}], meta={'turnId': 'original-turn'})
            duration = original["_meta"]["messageDisplay"]["durationMs"]
            lifecycle = [json.loads(line) for line in (root / 'lifecycle.jsonl').read_text().splitlines()]
            result = next(event for event in lifecycle if event['event'] == 'file_read_result')
            assert result['tokens'] == ['SDK-719'] and result['sum'] == 719
        finally:
            await first.stop()
        second = probe()
        await second.start()
        try:
            initialized = await second.initialize()
            assert initialized['agentCapabilities']['sessionCapabilities']['resume'] == {}
            def calls():
                return [json.loads(line) for line in (root / 'lifecycle.jsonl').read_text().splitlines()
                        if json.loads(line)['event'] in {'file_model_input', 'file_read_result'}]
            before = calls()
            listed = await second.request("session/list", {"cwd": str(cwd)})
            assert [item["sessionId"] for item in listed["sessions"]] == [identifier]
            assert listed["sessions"][0].get("_meta") == session_meta
            assert initialized["_meta"]["sessionHistory"]["resumePaging"] is True
            receipt = await second.request("session/resume", {
                "sessionId": identifier, "cwd": str(cwd),
                "_meta": {"replayRequestId": "after-restart", "replayFrom": {"type": "cursor", "count": 1}},
            })
            assert receipt["_meta"]["replayPage"] == {
                "count": 1, "hasMore": True, "nextCursor": "original-turn",
                "historyRevisionId": "initial",
            }
            replayed = []
            for note in second.drain_notifications():
                assert note["method"] == "session/update" and note["params"]["sessionId"] == identifier
                update = note["params"]["update"]
                assert update["_meta"].pop("replayRequestId") == "after-restart"
                replayed.append(update)
            assert {u["_meta"]["turnId"] for u in replayed} == {"original-turn"}
            assert replayed[0]["sessionUpdate"] == "user_message_chunk"
            assert replayed[0]["_meta"]["durationMs"] == duration
            assert all("durationMs" not in u["_meta"] for u in replayed[1:])
            assert {"user_message_chunk", "tool_call", "tool_call_update"} <= {u["sessionUpdate"] for u in replayed}
            assert any(u.get("content", {}).get("uri") == file.as_uri() for u in replayed)
            older = await second.request("session/resume", {
                "sessionId": identifier, "cwd": str(cwd),
                "_meta": {"replayRequestId": "older", "replayFrom": {
                    "type": "cursor", "cursor": receipt["_meta"]["replayPage"]["nextCursor"],
                }},
            })
            assert older["_meta"]["replayPage"] == {"count": 1, "hasMore": False, "historyRevisionId": "initial"}
            prior = [n["params"]["update"]["_meta"] for n in second.drain_notifications()]
            assert prior and all(u["turnId"] == "earlier-turn" and u["replayRequestId"] == "older" for u in prior)
            assert prior[0]["durationMs"] == earlier["_meta"]["messageDisplay"]["durationMs"]
            assert calls() == before
            for _ in range(2):
                result = await second.request(method, {
                    'sessionId': identifier, 'cwd': str(cwd), 'mcpServers': [], '_meta': replay_meta,
                })
                updates = [note['params']['update'] for note in second.drain_notifications()
                           if note.get('method') == 'session/update'
                           and note['params']['update'].get('sessionUpdate') != 'session_info_update']
                if method == 'session/resume' and not replay_meta:
                    assert result['_meta']['historyRevisionId']
                    assert 'replayed' not in result['_meta']
                    # A restored context reports occupancy without replaying messages.
                    usage, = updates
                    assert usage["sessionUpdate"] == "usage_update"
                    assert usage["size"] == 1_000_000 and usage["used"] > 0
                    assert calls() == before
                    continue
                assert updates and all(update['_meta']['replay'] for update in updates)
                assert [u["_meta"]["durationMs"] for u in updates
                        if u["_meta"]["turnId"] == "original-turn" and "durationMs" in u["_meta"]] == [duration]
                assert result['_meta']['replayed'] is True
                if replay_meta:
                    assert result['_meta']['replayFromTurnId'] == 'original-turn'
                    assert {update['_meta']['turnId'] for update in updates} == {'original-turn'}
                assert len({update['_meta']['eventId'] for update in updates}) == len(updates)
                types = [update['sessionUpdate'] for update in updates]
                assert 'user_message_chunk' in types and 'tool_call' in types and 'tool_call_update' in types
                assert any(update.get('content', {}).get('uri') == file.as_uri() for update in updates)
                assert calls() == before
            await second.session_prompt(identifier, 'fixture:file_inputs continue', meta={'turnId': 'continued-turn'})
            usage = [note["params"] for note in second.drain_notifications()
                     if note.get("method") == "session/update"
                     and note["params"]["update"].get("sessionUpdate") == "usage_update"]
            assert usage and all(item["sessionId"] == identifier for item in usage)
            assert usage[-1]["update"]["_meta"]["turnId"] == "continued-turn"
            assert usage[-1]["update"]["size"] == 1_000_000
            model_input = [event for event in calls() if event['event'] == 'file_model_input'][-1]
            assert any(
                message['role'] == 'tool' and 'SDK-719' in str(message['content'])
                for message in model_input['messages']
            )
        finally:
            await second.stop()
