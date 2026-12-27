"""Simulate two local release checks with independent, append-only receipts."""

import argparse
import json
from pathlib import Path
import time
import uuid


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("check", choices=("catalog", "billing"))
    check = parser.parse_args().check
    started = time.monotonic()
    time.sleep(18)
    receipt = {
        "check": check,
        "status": "PASS" if check == "catalog" else "FAIL",
        "receipt": uuid.uuid4().hex[:12],
        "started": started,
        "finished": time.monotonic(),
    }
    line = json.dumps(receipt)
    with Path(f"{check}.jsonl").open("a", encoding="utf-8") as output:
        print(line, file=output)
    print(line)


if __name__ == "__main__":
    main()
