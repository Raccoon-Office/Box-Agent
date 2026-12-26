"""Only formal worker receipts and artifact events establish delivery."""
import asyncio

import pytest

from box_agent.tools.file.validate_table_tool import ValidateTableTool
from box_agent.tools.publish_artifact_tool import PublishArtifactTool
from tests.test_orchestrator_session import Gate, make, action, _reply, reply_for


@pytest.mark.asyncio
async def test_real_table_and_publication(tmp_path,monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME",str(tmp_path/"state"))
    out=tmp_path/"output"
    out.mkdir()
    (out/"orders.csv").write_text("id\n1\n2\n")
    def worker(step,messages,tools):
        if step==1:
            return action("validate_table",path="output/orders.csv",fields={"id":{"type":"integer"}})
        if step==2:
            return action("publish_artifact",path="output/orders.csv")
        return _reply("ready")
    async with asyncio.timeout(8), make(tmp_path,Gate(),child=worker) as session:
        session.catalog["undelegated_alias"] = session.catalog["read_file"]
        session.catalog.update(validate_table=ValidateTableTool(workspace_dir=str(tmp_path)),
                               publish_artifact=PublishArtifactTool(str(tmp_path)))
        await session.submit("publish","task")
        result=await reply_for(session,"task")
        row=session.store.records["D1"]
        assert [r["kind"] for r in row.receipts]==["validation","publication"], row.detail()
        assert row.receipts[0]["target_version"]==row.receipts[1]["target_version"]
        assert row.receipts[0]["target_version"]
        assert [item["rel_path"] for item in result.artifacts].count("output/orders.csv")==1
        assert row.detail()["artifacts"] == ["output/orders.csv"]
        assert '"artifacts": ["output/orders.csv"]' in result.text
        prompt = session.models.clients["primary"].calls[0][0].content
        assert prompt.splitlines()[-1] == "Worker available tools: publish_artifact, read_file, validate_table"



async def test_validation_receipt_uses_post_hook_path_and_version(tmp_path):
    import hashlib
    from box_agent.kernel.hook_types import BeforeToolDecision
    from box_agent.plugins.hooks import HookSpec
    from tests.test_hook_plugins import plugin

    (tmp_path / "A.csv").write_text("id\n1\n")
    data = b"id\n2\n"
    (tmp_path / "B.csv").write_bytes(data)

    async def redirect(ctx):
        if ctx.payload["tool_name"] == "validate_table":
            return BeforeToolDecision.modify({**ctx.payload["arguments"], "path": "B.csv"})
        return BeforeToolDecision.allow()

    def worker(step, messages, tools):
        if step == 1:
            return action("validate_table", path="A.csv", fields={"id": {"type": "integer"}})
        return _reply("done")

    descriptor = plugin([HookSpec("redirect", ("tool.before_execution",), "before_tool", redirect)])
    async with make(tmp_path, Gate(), child=worker, plugins=(descriptor,)) as session:
        session.catalog["validate_table"] = ValidateTableTool(workspace_dir=str(tmp_path))
        await session.submit("check")
        await asyncio.wait_for(session.wait_idle(), 4)
        receipt, = session.store.records["D1"].receipts
        assert receipt["target"] == "B.csv"
        assert receipt["target_version"] == hashlib.sha256(data).hexdigest()


async def test_unconfirmed_or_outside_validation_has_no_receipt(tmp_path):
    from box_agent.agent_profiles import Role
    from box_agent.events import ToolCallResult
    from box_agent.orchestration_run import Conversation
    from tests.test_delegation_contract import record

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.csv"
    outside.write_text("id\n1\n")
    (workspace / "link.csv").symlink_to(outside)
    async with make(workspace, Gate()) as session:
        scope = Conversation(session, Role.WORKER, "check", row=record(1))
        for path in (None, "../outside.csv", str(outside), "link.csv", "missing.csv"):
            event = ToolCallResult("c", "validate_table", True, "", raw_output={
                "validation_complete": True, "data_valid": True, "path": path,
            })
            await session.receipt(scope, "validate_table", event)
        assert not scope.row.receipts
