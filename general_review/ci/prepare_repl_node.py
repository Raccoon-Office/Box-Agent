"""Provide a known Node for macOS CI and surface sandbox startup errors before pytest."""
from pathlib import Path
import subprocess
import sys

from box_agent._vendor.mac_cua import cua_adapter
from box_agent.plugins.repl.worker_sandbox import sandbox_command
from box_agent.tools.runtime import DEFAULT_NODE_VERSION, NodeRuntimeManager


def main() -> None:
    manager = NodeRuntimeManager(root=Path(sys.prefix) / "ci-repl-node")
    node = manager.install_macos().executable_path
    if not node:
        raise RuntimeError("Managed Node installation did not provide an executable")
    script = Path(cua_adapter.__file__).with_name("cua_repl.mjs")
    print(f"Testing confined REPL with Node {DEFAULT_NODE_VERSION} at {node}", file=sys.stderr, flush=True)
    # Do not pass the CI runner's terminal or log file descriptors to the sandbox.
    probe = subprocess.run(
        [*sandbox_command(node, script), "--self-test"], cwd="/", env={},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
    )
    if probe.returncode or probe.stdout.strip() != "CUA_REPL_OK":
        raise SystemExit(f"Confined REPL self-test failed (exit {probe.returncode}): {probe.stderr.strip()}")
    print(probe.stdout.strip(), file=sys.stderr)
    print(node)


if __name__ == "__main__":
    main()
