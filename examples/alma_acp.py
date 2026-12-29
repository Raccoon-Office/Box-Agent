#!/usr/bin/python3 -I
"""Launch Box-Agent for Alma on macOS, optionally with a different ACP executable."""
import json
import os
import subprocess
import sys


DEFAULT_AGENT = "/Applications/商汤小浣熊.app/Contents/Resources/box-agent-runtime/bin/box-agent-acp"

# Box-Agent sends these display events without a matching tool_call. Alma
# otherwise creates a tool for each one and reports a missing result at turn end.
NOTICES = {
    "agent_activity_v1": "agent-activity-",
    "agent_progress": "agent-progress-",
    "llm_output": "llm-output-",
    "turn_usage": "turn-usage-",
    "follow_up_suggestions": "follow-up-suggestions-",
}


def is_notice(line: bytes) -> bool:
    if b"tool_call_update" not in line:
        return False
    try:
        frame = json.loads(line)
        if frame.get("method") != "session/update" or "id" in frame:
            return False
        update = frame["params"]["update"]
        if update["sessionUpdate"] != "tool_call_update":
            return False
        # Preserve real tool fields (including failure status) and new extensions.
        if update.keys() - {"sessionUpdate", "toolCallId", "rawOutput", "_meta"}:
            return False
        prefix = NOTICES.get(update["rawOutput"]["type"])
        return bool(prefix and update["toolCallId"].startswith(prefix))
    except (KeyError, TypeError, AttributeError, ValueError, RecursionError):
        return False  # Leave malformed or unfamiliar frames for the ACP client.


def main() -> None:
    if sys.argv[1:] == ["--filter"]:
        try:
            for line in sys.stdin.buffer:
                if not is_notice(line):
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
        except BrokenPipeError:
            os._exit(1)
        return

    command = sys.argv[1:] or [DEFAULT_AGENT]
    if not os.path.isabs(command[0]):
        sys.exit("Use an absolute path to box-agent-acp.")

    # Replace this process with the agent so Alma still owns its lifecycle.
    # Only stdout passes through the filter. Stdin and stderr stay connected.
    reader, writer = os.pipe()
    subprocess.Popen([sys.executable, "-I", __file__, "--filter"], stdin=reader)
    os.close(reader)
    os.dup2(writer, 1)
    os.close(writer)
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
