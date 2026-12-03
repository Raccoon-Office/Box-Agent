"""Opt-in slow read for real ACP cancellation tests; never a release entry."""

import time

from box_agent.schema import StreamEvent
from box_agent.tools.file import read_tool
from tests import desktop_runtime_fixture as fixture


def main():
    original_install = fixture.install_fixture
    original_generate = fixture.FixtureLLM.generate_stream

    def install(acp, root):
        original_install(acp, root)
        scan = read_tool._scan_read_page

        def gated_scan(stream, offset, limit):
            if str(getattr(stream, "name", "")).endswith("synthetic-slow.txt"):
                (root / "file-reader-started").touch()
                fixture.record_lifecycle("file_reader_started")
                try:
                    deadline = time.monotonic() + 20
                    while not (root / "file-reader-release").exists():
                        if time.monotonic() > deadline:
                            raise TimeoutError("Synthetic read gate was not released")
                        time.sleep(0.01)
                    return scan(stream, offset, limit)
                finally:
                    (root / "file-reader-exited").touch()
                    fixture.record_lifecycle("file_reader_exited")
            return scan(stream, offset, limit)

        read_tool._scan_read_page = gated_scan

        async def generate(self, messages, tools=None, **kwargs):
            if fixture.scenario.get() != "file_read_cancel":
                async for event in original_generate(self, messages, tools=tools, **kwargs):
                    yield event
                return
            if not any(message.role == "tool" for message in messages):
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    fixture.call("read_file", {"path": str(root / "synthetic-slow.txt")}, 0),
                ])
            else:
                yield StreamEvent(type="text", delta="synthetic read completed")
                yield StreamEvent(type="finish", finish_reason="stop")

        fixture.FixtureLLM.generate_stream = generate

    fixture.install_fixture = install
    fixture.main()


if __name__ == "__main__":
    main()
