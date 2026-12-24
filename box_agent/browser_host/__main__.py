"""Run the Chrome workspace on loopback only."""

import argparse
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-root", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--auth-file", type=Path, help="Dedicated Raccoon test auth.json")
    parser.add_argument("--model", required=True)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--bash", type=Path, default=Path("C:/Program Files/Git/usr/bin/bash.exe"))
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be in 1..65535")
    with TemporaryDirectory(prefix="box-browser-") as temp:
        home = Path(temp)
        if args.auth_file:
            home = args.auth_file.resolve().parent
            if home.name == "config":
                home = home.parent
        os.environ["BOX_AGENT_HOME"] = str(home)
        # Native runtime defaults read BOX_AGENT_HOME at module import.
        from .server import BrowserHost

        host = BrowserHost(**vars(args))
        uvicorn.run(
            host, host="127.0.0.1", port=args.port, proxy_headers=False,
            ws="none", lifespan="on", access_log=False,
        )


if __name__ == "__main__":
    main()
