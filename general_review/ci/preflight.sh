#!/usr/bin/env bash

set -euo pipefail

echo "[G1.1] Install locked dependencies"
uv sync --frozen --all-extras

echo "[G1.2] Compile Python sources"
uv run python -m compileall -q box_agent

if [[ "$(uname -s)" == Darwin ]]; then
  # Use the same Node distribution as the runtime build for the real REPL tests.
  BOX_AGENT_TEST_REPL_NODE="$(uv run python -m general_review.ci.prepare_repl_node)"
  export BOX_AGENT_TEST_REPL_NODE
fi

echo "[G1.3] Run the Box-Agent test suite"
bash general_review/ci/test.sh

echo "[G1.4] Build source and wheel distributions"
uv build
