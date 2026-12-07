"""Real ACP and BashTool with a deterministic LibreOffice invocation."""

import json
import shlex

from box_agent.schema import StreamEvent
from tests import desktop_runtime_fixture as fixture


def main():
    original_install = fixture.install_fixture
    original_generate = fixture.FixtureLLM.generate_stream

    def install(acp, root):
        original_install(acp, root)

        async def generate(self, messages, tools=None, **kwargs):
            if fixture.scenario.get() != "libreoffice":
                async for event in original_generate(self, messages, tools=tools, **kwargs):
                    yield event
                return
            call_id = "fixture-libreoffice"
            result = next((message for message in messages
                           if message.role == "tool" and message.tool_call_id == call_id), None)
            if result is None:
                # The fixture owns this path-only instruction; no model/provider is called.
                content = "\n".join(
                    message.content if isinstance(message.content, str) else "\n".join(
                        block.get("text", "") for block in message.content if block.get("type") == "text"
                    ) for message in messages if message.role == "user"
                )
                args = next(json.loads(line) for line in content.splitlines() if line.startswith('{"input":'))
                command = shlex.join([
                    fixture.os.environ["BOX_AGENT_SOFFICE"], "--headless", "--convert-to", "pptx",
                    "--outdir", args["output"], args["input"],
                ])
                invocation = fixture.call("bash", {"command": command}, 0)
                invocation.id = call_id
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[invocation])
            else:
                yield StreamEvent(type="text", delta=str(result.content))
                yield StreamEvent(type="finish", finish_reason="stop")

        fixture.FixtureLLM.generate_stream = generate

    fixture.install_fixture = install
    fixture.main()


if __name__ == "__main__":
    main()
