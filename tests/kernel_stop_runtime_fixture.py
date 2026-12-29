"""Real Python kernels with a synthetic model; no provider or installation."""

import sys

from box_agent.schema import StreamEvent
from box_agent.tools.jupyter_tool import SandboxEnvironment
from tests import desktop_runtime_fixture as fixture


def main():
    original_install = fixture.install_fixture
    original_generate = fixture.FixtureLLM.generate_stream

    def install(acp, root):
        original_install(acp, root)

        async def verify_existing(self, on_progress=None):
            # pytest's interpreter already includes ipykernel; never install.
            assert self.python_path == fixture.Path(sys.executable)

        SandboxEnvironment._verify_packages = verify_existing

        async def generate(self, messages, tools=None, **kwargs):
            mode = fixture.scenario.get()
            if mode not in {"kernel_stop", "kernel_resume", "kernel_peer", "kernel_error"}:
                async for event in original_generate(self, messages, tools=tools, **kwargs):
                    yield event
                return
            call_id = f"fixture-{mode}"
            result = next((message for message in messages
                           if message.role == "tool" and message.tool_call_id == call_id), None)
            if result is None:
                code = ("import os, time\nfrom pathlib import Path\n"
                        f"Path('{mode}.pid').write_text(str(os.getpid()))\n")
                code += "time.sleep(60)" if mode == "kernel_stop" else "print(6 * 7)"
                if mode == "kernel_error":
                    code = "print('saved row 21')\nraise ValueError('bad input')"
                invocation = fixture.call("execute_code", {"code": code, "timeout": 90}, 0)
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
