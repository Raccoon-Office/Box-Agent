"""Small private model input stays below the real budget on the ACP transport."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pytest

from box_agent.config import Config
from box_agent.llm.private_text import text_template
from tests.acp_host.probe import AcpHostProbe


def test_private_text_preserves_packaged_safety_and_language():
    packaged = (Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8")
    template = text_template(packaged)
    assert "{AGENT_ROLE}" in template and "{IDENTITY_DISCLOSURE}" in template
    assert packaged.split("### Safety")[1].split("{SANDBOX_INFO}")[0] in template
    assert "<language_principles>" in template
    assert text_template("custom prompt") is None


@pytest.mark.asyncio
async def test_private_small_binding_projects_text_and_keeps_other_requests_independent():
    root = Path(__file__).resolve().parents[1]
    (root / "workspace").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=root / "workspace") as directory:
        probe = AcpHostProbe(command=[sys.executable, "-m", "tests.desktop_runtime_fixture"],
                             cwd=root, env={"BOX_AGENT_DESKTOP_TEST_ROOT": directory,
                                            "BOX_AGENT_DESKTOP_TEST_SMALL_MODEL": "1"}, timeout_s=30)
        await probe.start()
        try:
            await probe.initialize()
            first = await probe.session_new(cwd=directory)
            reply = await probe.session_prompt(first, "What is 6 times 7?", meta={"marketSkillIds": []})
            assert reply["_meta"]["ok"], reply
            oversized = await probe.session_prompt(first, "full tool profile")
            assert oversized["_meta"].get("errorCode") == "CONTEXT_INPUT_BUDGET_EXCEEDED", oversized
            other = await probe.session_new(cwd=directory)
            normal = await probe.session_prompt(other, "still available", meta={"marketSkillIds": []})
            assert normal["_meta"]["ok"]
        finally:
            await probe.stop()
