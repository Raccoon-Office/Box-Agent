"""Independent v1 contract examples, including a replayable historical log."""
import json
from importlib.resources import files

from jsonschema import Draft202012Validator

from box_agent.cloud.backend import READS, WRITES
from box_agent.cloud.contracts import parse_event
from box_agent.cloud.database import SessionStore


def schema(name):
    path = files("box_agent.cloud").joinpath("contracts").joinpath(name + ".schema.json")
    return json.loads(path.read_text(encoding="utf-8"))


def test_standalone_schema_validation():
    scope = dict(tenantId="t", userId="u", workspaceId="ws", sessionId="s1")
    common = dict(schemaVersion=1, scope=scope)
    run = dict(common, runId="r1")
    event = dict(schemaVersion=1, runId="r1", sequence=1, type="text", payload=dict(delta="ok"))
    vector = {
        "inbox_event": dict(common, eventId="m1", type="user.message", payload={"text": "question"}),
        "run_request": dict(run, profile="assistant", inputIds=["m1"], ownerEpoch=1),
        "run_control": dict(run, eventId="m2", type="run.cancel", payload={"runId": "r1"}),
        "run_event": event,
        "session_event": historical()[0],
        "delegation": dict(common, operationId="op", sessionId="c1", turnId="t1", deviceId="managed-01",
                           status="running", progress={}),
        "operation": dict(run, ownerEpoch=1, method="context.get", params={}, operationId="op"),
        "output_event": dict(common, eventId="output", event=event, sequence=1),
    }
    for name, sample in vector.items():
        definition = schema(name)
        Draft202012Validator.check_schema(definition)
        validator = Draft202012Validator(definition)
        validator.validate(sample)
        assert not validator.is_valid({**sample, "schemaVersion": 2})
    for method in ("device.list", "session.start", "session.send", "session.search", "approval.resolve"):
        assert not Draft202012Validator(schema("operation")).is_valid({**vector["operation"], "method": method})
    assert set(schema("operation")["properties"]["method"]["enum"]) == READS | WRITES
    assert parse_event(json.dumps(vector["inbox_event"])) == vector["inbox_event"]


def test_scope_hash_matches_the_independent_2c_producer():
    from box_agent.cloud.contracts import Scope

    scope = Scope("lab", "synthetic", "workspace", "direct")
    assert scope.key == "9d868e43da9de918a91319ec0dc2fbd2753f73bcc35ec8289c6e6f4ef3b48cbe"


def historical():
    return [
        dict(schemaVersion=1, sequence=1, record={
            "type": "user/message", "seq": 0, "time": 1, "surfaceOp": "append",
            "data": {"role": "user", "content": "question", "source": "user"},
        }),
        dict(schemaVersion=1, sequence=2, record={
            "type": "assistant/message", "seq": 1, "time": 2, "surfaceOp": "append",
            "data": {"turn": 1, "step": 1, "message": {"role": "assistant", "content": "answer"}},
        }),
    ]


def test_replay_v1_without_python_serialization(db, batch):
    lease = batch.lease
    with db.owned(lease) as tx:
        for i, item in enumerate(historical()):
            tx.execute("INSERT INTO agent_session_events(sid,seq,body) VALUES (?,?,?)", lease.key, i, json.dumps(item))
        tx.execute("UPDATE agent_sessions SET log_size=2 WHERE sid=?", lease.key)
    log = SessionStore(db, lease).open()
    assert [m.content for m in log.replay().messages] == ["question", "answer"]
    log.close()
