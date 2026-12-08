"""Real ACP and BashTool with a deterministic LibreOffice invocation."""

import json
import shlex
import threading
import time

from box_agent.schema import StreamEvent
from tests import desktop_runtime_fixture as fixture


def main():
    original_install = fixture.install_fixture
    original_generate = fixture.FixtureLLM.generate_stream

    def install(acp, root):
        original_install(acp, root)

        if fixture.os.environ.get("BOX_AGENT_DESKTOP_TEST_SOFFICE_HASH_GATE") == "1":
            from box_agent.tools import permissions

            original_identity = permissions._executable_identity
            arm = root / "soffice-hash-arm"
            entered = root / "soffice-hash-entered.json"
            release = root / "soffice-hash-release"

            def controlled_identity(path, expected_size):
                # Delay only one explicitly armed fingerprint. The real hash
                # still executes after release; no permission result is mocked.
                try:
                    arm.unlink()
                except FileNotFoundError:
                    return original_identity(path, expected_size)
                ready = entered.with_suffix(".tmp")
                ready.write_text(json.dumps({
                    "path": str(path), "thread": threading.current_thread().name,
                }))
                ready.replace(entered)
                released = threading.Event()

                def watch_release():
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline and not released.is_set():
                        if release.is_file():
                            released.set()
                            return
                        released.wait(0.01)

                watcher = threading.Thread(target=watch_release, daemon=True)
                watcher.start()
                try:
                    if not released.wait(15):
                        raise TimeoutError("LibreOffice fingerprint fixture was not released")
                    return original_identity(path, expected_size)
                finally:
                    released.set()
                    watcher.join(timeout=1)

            permissions._executable_identity = controlled_identity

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
                arguments = [
                    fixture.os.environ["BOX_AGENT_SOFFICE"], "--headless", "--convert-to", "pptx",
                ]
                if not args.get("default_output"):
                    arguments.extend(["--outdir", args["output"]])
                command = shlex.join([*arguments, args["input"]])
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
