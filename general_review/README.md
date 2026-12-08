# Box-Agent review assets

This directory contains repository-owned executable assets used by review and
CI infrastructure. It does not contain a deployment configuration for
`teamwork_review_agents`.

- `ci/preflight.sh` is the deterministic Box-Agent CI command.
- `vote/` is the optional G2 vote review: parallel read-only hunters,
  independent verifier votes, and a deterministic tally. See
  `vote/README.md`.
- `../docs/PR_REVIEW_STANDARD.md` and
  `../docs/PR_REVIEW_STANDARD_CN.md` define the repository-specific review
  standard.

Ordinary local commits use the [focused development checks](../CONTRIBUTING.md#development-process).
Before PR merge, run full Preflight from the repository root for the current
PR Head SHA:

```bash
bash general_review/ci/preflight.sh
```

For only the full test suite, use the same entry point as GitHub CI:

```bash
bash general_review/ci/test.sh
```

The main suite uses pytest-xdist CPU autodetection with at most four workers.
Tests in each main-suite file stay on one worker. Offline ACP capture tests run
afterward with at most two workers, distributing individual cases to balance the
largest module. Both suites print their 20 slowest phases. The existing main-suite
MCP timeout exclusion and all test selections are unchanged. The install,
compile, test and build gates still stop on the first failure. To run both suites
serially with the same selection:

```bash
PYTEST_XDIST_AUTO_NUM_WORKERS=0 bash general_review/ci/test.sh
```

Keep targeted iteration on direct pytest commands, which stay serial by default:

```bash
uv run pytest tests/test_web_extract.py -q
```

Timing-sensitive fixtures wait for child-process readiness before starting the
behavior's deadline, and heartbeat tests use events and controlled clocks.
MCP close-timeout overrides apply only to the deliberately stalled phase.
The real output-kernel test isolates its sandbox, package directory and session
state; FIFO and kernel failures report phases and stacks without extending the
five-second write or 30-second kernel-setup deadlines. These changes do not
alter product timeout policies or reduce partial-result and cleanup assertions.

On the same macOS ARM64 checkout, the serial baseline was 576.17 seconds and the
four-worker run was 180.83 seconds, both with 9,238 passed and 305 skipped. These
are local measurements; platform/dependency skips and host load affect results.
The shared entry was then rerun in 173.99 seconds with 9,245 passed and the same
305 skipped, including seven new runner contract tests.
ASR packet test fixtures also fix gzip timestamps, so worker collection remains
identical across different wall-clock times; the test selection stays intact.

On 2026-12-04, a macOS ARM64 comparison on 12 logical CPUs and 24 GiB RAM ran the
same 233 offline ACP cases in 60.04 seconds serially and 43.85 seconds with two
workers distributing cases individually, a 27% reduction. Four workers took
42.57 seconds, so the new default uses two to limit resource use. All case IDs
and outcomes matched. Increasing the main-suite limit to six did not establish
a stable gain: it took 258.52 seconds versus 281.58 and 261.41 seconds for the
four-worker controls. Keep the four-worker main-suite limit. These main-suite
runs all retained the same four baseline failures; they were not passing runs.

Provider credentials, Agent prompts, scanner rules, SQLite data, logs, and
other deployment state belong to the external `teamwork_review_agents`
installation and must not be committed here.
