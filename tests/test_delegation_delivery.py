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
        session.catalog.update(validate_table=ValidateTableTool(workspace_dir=str(tmp_path)),
                               publish_artifact=PublishArtifactTool(str(tmp_path)))
        await session.submit("publish","task")
        result=await reply_for(session,"task")
        row=session.store.records["D1"]
        assert [r["kind"] for r in row.receipts]==["validation","publication"], row.detail()
        assert row.receipts[0]["target_version"]==row.receipts[1]["target_version"]
        assert row.receipts[0]["target_version"]
        assert [item["rel_path"] for item in result.artifacts].count("output/orders.csv")==1

