"""Wall-clock workload probe. Opt in with BOX_ORCH_WALL_SECONDS=3,35,180,660."""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from box_agent.session_log import SessionLog
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.jobs import JobOutputTool
from tests.test_orchestrator_session import Gate, action, current, make, reply_for, _reply


async def workload(root: Path, seconds: int):
    # Consume a paced stream of order lines. Real subprocess, I/O, clock and kernel.
    root.mkdir()
    (root / "aggregate.py").write_text(
        "import time,sys,pathlib\n"
        "root=pathlib.Path('.')\n"
        "start=time.monotonic()\n"
        "n=int(sys.argv[1])\n"
        "with open('orders.csv','w') as f:\n"
        "    for i in range(1,n+1):\n"
        "        print(i,i*3,sep=',',file=f,flush=True)\n"
        "        time.sleep(max(0,start+i-time.monotonic()))\n"
        "total=sum(int(s.split(',')[1]) for s in root.joinpath('orders.csv').read_text().splitlines())\n"
        "print('TOTAL',total)\n"
    )
    gate = Gate()
    expected = f"TOTAL {3*seconds*(seconds+1)//2}"
    def worker(step, messages, tools):
        if current(messages).content == "fast":
            if messages[-1].role == "tool":
                return _reply("finished fast")
            return action("read_file", path="fast")
        if not any(m.role == "tool" for m in messages):
            return action("bash", command=f"python3 aggregate.py {seconds}")
        if expected in str(messages):
            return _reply("verified " + expected)
        # Long probes cross the foreground timeout. Keep collecting the same job.
        receipt = next(m.content for m in messages if m.role == "tool")
        if "[bash_id]:\n" in receipt:
            job_id = receipt.split("[bash_id]:\n", 1)[1].splitlines()[0]
            return action("job_output", job_id=job_id, wait=True, timeout_ms=300_000)
        return _reply("missing total")
    log = SessionLog.create(root / "history", session_id="wall", cwd=root)
    started = time.monotonic()
    timings = []
    try:
        async with asyncio.timeout(seconds + 30), make(root, gate, log=log, child=worker) as session:
            session.catalog["bash"] = BashTool(workspace_dir=str(root), non_interactive=True,
                                               allow_full_access=False, default_timeout_seconds=25)
            session.catalog["job_output"] = JobOutputTool()
            first = await session.submit("slow", "original")
            assert first.accepted == ("D1",)
            async with asyncio.timeout(8):
                while not (root / "orders.csv").exists():
                    assert "D1" in session.branches, session.store.records["D1"].text
                    await asyncio.sleep(.03)
            for i, fraction in enumerate((.1, .5, .86)):
                await asyncio.sleep(max(0, started + fraction * seconds - time.monotonic()))
                t = time.monotonic()
                assert (await session.submit("question")).text == "independent answer"
                timings.append(round(1000 * (time.monotonic() - t), 2))
                if i == 0:
                    await session.submit("fast", "short")
                    assert "finished fast" in (await reply_for(session, "short")).text
                assert "D1" in session.branches
                print(seconds, "follow-up", i+1, timings[-1], "ms", flush=True)
            await session.wait_idle()
            row = session.store.records["D1"]
            assert row.status == "completed" and row.delivered and expected in row.text, row.detail()
            assert len((root / "orders.csv").read_text().splitlines()) == seconds
            assert len(list(log.events_of_type("orchestration/delivered"))) == 2
            print(json.dumps(dict(seconds=seconds, duration=round(time.monotonic()-started, 2),
                                  responses_ms=timings, result=row.text)), flush=True)
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("BOX_ORCH_WALL_SECONDS") or sys.platform=="win32",
                    reason="Opt-in paced subprocess workload")
async def test_wall_clock(tmp_path):
    times = [int(x) for x in os.environ["BOX_ORCH_WALL_SECONDS"].split(",")]
    results = await asyncio.gather(*(workload(tmp_path / str(n), n) for n in times), return_exceptions=True)
    for item in results:
        if isinstance(item, BaseException):
            raise item

