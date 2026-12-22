"""ACP server entry point."""

import sys

from box_agent.acp import main as run_server
from box_agent.acp.runtime_entry import INSPECT_STANDARD_PLUGIN_ARG, MANAGE_PLUGINS_ARG, main as runtime_main


def main() -> None:
    if sys.argv[1:2] == [INSPECT_STANDARD_PLUGIN_ARG] or sys.argv[1:] == [MANAGE_PLUGINS_ARG]:
        runtime_main()
    else:
        run_server()


if __name__ == "__main__":
    main()
