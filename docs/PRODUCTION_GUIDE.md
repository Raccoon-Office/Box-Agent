# Agent Production Guide

> A Complete Guide from Demo to Production

## Table of Contents

- [1. Runtime Capabilities](#1-runtime-capabilities)
- [2. Upgrade Directions](#2-upgrade-directions)
- [3. Production Deployment](#3-production-deployment)
  - [3.1 Standalone Runtime (Electron / Desktop Apps)](#31-standalone-runtime-electron--desktop-apps)
  - [3.2 (Reserved)](#32-reserved)
  - [3.3 Container Deployment](#33-container-deployment-recommendations)
  - [3.4 Resource Limits](#34-resource-limit-configuration)
  - [3.5 Linux Permissions](#35-linux-account-permission-restrictions)

---

## 1. Runtime Capabilities

Box-Agent now ships as both a Python package and a standalone ACP runtime for desktop hosts. This guide focuses on deployment constraints and operational hardening.

### Implemented Capabilities

| Feature                | Current Implementation                                                                                                |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------- |
| **Context Management** | ✅ Cross-session memory via MemoryManager; staged argument/tool-result compaction plus token-triggered summaries |
| **Tool Calling**       | ✅ Basic Read/Write/Edit/Bash                                                                                          |
| **Error Handling**     | ✅ Humanized provider errors, retry support, and ACP error propagation                                                 |
| **Logging**            | ✅ Structured ACP diagnostics on stderr and optional log files                                                         |


## 2. Upgrade Directions

### 2.1 Advanced Context Management

- Introduce distributed file systems for unified context persistence management and backup
- Use more precise methods for token counting
- Introduce more strategies for message compression, including keeping the most recent N messages, preserving fixed metadata, prompt optimization for summarization, introducing recall systems, etc.

### 2.2 Model Fallback Mechanism

Currently using a single fixed model, which will directly report errors on failure.

- Introduce a model pool by configuring multiple model accounts to improve availability
- Introduce automatic health checks, failure removal, circuit breaker strategies for the model pool

### 2.3 Model Hallucination Detection and Correction

Currently directly trusts model output without validation mechanism

- Perform security checks on input parameters for certain tool calls to prevent high-risk actions
- Perform reflection on results from certain tool calls to check if they are reasonable

## 3. Production Deployment

### 3.1 Standalone Runtime (Electron / Desktop Apps)

For embedding Box Agent in Electron or other desktop applications, use the standalone runtime binary. It bundles Python and all dependencies — no external Python installation required.

#### Downloading

```bash
# Download the latest published runtime (currently v0.8.71)
gh release download --repo Raccoon-Office/Box-Agent \
  --pattern "box-agent-runtime-*.tar.gz"
```

The package version in the source tree may be newer than the latest published
runtime. Check [Release State](RELEASE_STATE.md) before embedding an artifact;
never construct a download URL from the development version unless that tag and
asset actually exist.

#### Directory Structure

After extraction:
```
box-agent-runtime/
├── manifest.json     # Machine-readable metadata
├── VERSION           # Plain text version string
├── bin/
│   ├── box-agent-acp # Main executable
│   └── _internal/    # Bundled Python runtime + packages
└── runtimes/
    └── node/         # Bundled macOS Node.js runtime for skill scripts
```

`manifest.json` declares both the default ACP entry and bundled stdio MCP
servers. Box-Agent resolves each relative `entry` from the runtime directory
and reconciles it into the user-owned `~/.box-agent/config/mcp.json` before
both CLI and ACP MCP discovery. Hosts may also consume the same declaration
directly, but no OfficeV3-specific registration step is required:

```json
{
  "entry": "bin/box-agent-acp",
  "mcp_servers": {
    "box-agent-web-extract": {
      "entry": "bin/box-agent-acp",
      "args": ["--web-extract-mcp"],
      "transport": "stdio"
    }
  }
}
```

#### Spawning from Host Process

```typescript
// Example: Node.js / Electron
import { spawn } from 'child_process';

const proc = spawn('build-resources/box-agent-runtime/bin/box-agent-acp', [], {
  stdio: ['pipe', 'pipe', 'pipe'],
  env: {
    ...process.env,
    BOX_AGENT_LOG_LEVEL: 'INFO',
    BOX_AGENT_LOG_FILE: '/tmp/box-agent.log',
  },
});

// stdin/stdout: ACP JSON-RPC protocol (pure, no stray bytes)
// stderr: diagnostic logs (safe to pipe to host logger)
```

The bootstrap also registers the hosted `web_search` MCP. On first migration it
enables the previously disabled template entries; later starts preserve an
explicit user `disabled` choice. Existing hosted-search URLs remain host/user
owned so desktop test, pre-production, and production routes do not overwrite
each other; runtime-relative executable paths are still refreshed from the
active manifest. Source installs use the `box-agent-web-extract-mcp` console
script when no frozen manifest is available.

The `web_extract` MCP declaration reuses the built-in tool's explicit parameter
schema to avoid missing-`type` errors from nullable unions in some Gemini
gateways. Only `url` is required. Model callers should omit unused `model` and
`max_output_tokens` arguments instead of sending `null`; supplied values must
be a string and a positive integer respectively, with no undeclared arguments.
The MCP execution entrypoint still accepts direct legacy calls with `null`.
Packaged users need a runtime update, an MCP/host restart, and a retry with the
original model; source tests do not establish that deployment result.

The dedicated Windows builder consumes the same PyInstaller hidden-import,
collection, and runtime-manifest helpers as the generic builder. This keeps the
`web_extract` dispatch and `mcp_servers` declaration identical for
`bin/box-agent-acp.exe`; do not add Windows-only copies of those contracts.

The Windows-specific `scripts/build_win_runtime.py` defaults to a slim ACP build;
`--bundled-python-sandbox` produces the full Python/Node/PortableGit bundle.
`--exe-only` updates `bin/`, `skills/`, `config/`, the manifest, and version while
keeping the installed stable runtimes. Its selected profile must match the existing
manifests in the output directory and any `--install-to` target. Full-bundle incremental builds
still need `--bundled-python-sandbox`. A profile mismatch, missing manifest, or
unknown profile is rejected before any build changes. To switch profiles, omit
`--exe-only` and run a clean build, preferably in a separate output directory.

The Windows builder installs its Python dependencies and PyInstaller at the versions in `uv.lock`.
On hosts with only Python and pip, the builder installs uv first.
The build host also needs Node.js 22–24 and npm on PATH. Clean builds and
incremental updates install the locked Windows x64 PPT renderer dependencies
in the Skill directory so clients can export offline.

#### Key Constraints

| Channel | Content | Rule |
|---------|---------|------|
| **stdout** | ACP JSON-RPC only | Zero diagnostic output. Any stray byte breaks the protocol. |
| **stderr** | Logs, tool loading status, warnings | Safe to capture for debugging. |
| **stdin** | ACP JSON-RPC requests | Host sends `initialize`, `newSession`, `prompt`, `cancel`. |

#### Debug Logging

Control via environment variables:

| Variable | Values | Default |
|----------|--------|---------|
| `BOX_AGENT_LOG_LEVEL` | `DEBUG`, `INFO`, `WARN`, `ERROR` | `INFO` |
| `BOX_AGENT_LOG_FILE` | File path | *(stderr only)* |
| `BOX_AGENT_LOG_FORMAT` | `text`, `json` | `text` |

#### Building from Source

Box-Agent, ACP Eval and Trace Viewer require Python 3.12.x. Patch versions may differ, for example 3.12.13 for development and 3.12.6 for portable Windows builds. A single minor version keeps dependency resolution, builds and CI on the same Python APIs.

Run these commands from the repository root. uv selects 3.12 and syncs the environment. You may need to reinstall packages added manually to an older environment. If the interpreter still mismatches, check `UV_PYTHON` and any explicit builder paths. Sync both architecture environments separately for dual macOS builds.

Local Linux builds use the manylinux `cp312-cp312` interpreter. The cloud AIO dependency image still declares `cpython-310`. Upgrade that image, rebuild native dependencies, update the build check and verify the sandbox before rolling out to the cloud.

```bash
uv sync --locked --all-extras --python 3.12
uv run --locked python --version  # Python 3.12.x
uv run box-agent-build-runtime --version X.Y.Z
```

Produces `dist/runtime/box-agent-runtime-v{version}-{platform}-{arch}.tar.gz`.

To build the archive and install it into officev3 `build-resources` in one
command:

```bash
uv run box-agent-build-runtime --version X.Y.Z --install-officev3
```

The command auto-detects the usual `Dev/frontend/officev3` checkout. Use
`--install-officev3 /path/to/officev3` or set `BOX_AGENT_OFFICEV3_DIR` for a
different layout.

Supported platforms: `darwin-arm64`, `darwin-x64`, `linux-x64`, `linux-arm64`, `win32-x64`.

Build the current machine architecture:

```bash
uv run box-agent-build-runtime
```

Build macOS Intel/x64 from an Apple Silicon Mac:

```bash
.venv-x64/bin/python -m box_agent.build_runtime_cli --target darwin-x64 --output dist/runtime-darwin-x64
```

This requires an existing x86_64 Python environment with the project and
PyInstaller dependencies installed. Check the actual process architecture and
dependency consistency before building:

```bash
.venv-x64/bin/python -c 'import platform; print(platform.machine())'
uv pip check --python .venv-x64/bin/python
```

For a single-command ARM + Intel release from the same current source snapshot:

```bash
uv run box-agent-build-runtime --mac-all --version 0.9.13 --dry-run
uv run box-agent-build-runtime --mac-all --version 0.9.13
```

This requires prepared ARM `.venv` and Intel `.venv-x64` environments with the same
Python major/minor and PyInstaller version. Override their Python executables using
`--arm-python PATH` and `--intel-python PATH`. Builds and caches are isolated; both
archives are validated before being promoted together into `dist/runtime/`, with
SHA-256 sidecars and a source-snapshot report. Existing versioned files are never
overwritten. No GitHub upload or host installation is performed. This mode requires
an explicit stable version and cannot be combined with single-target or install flags.
See the [full workflow](PRODUCTION_GUIDE_CN.md#macos-双架构一次构建).

Single-target environment defaults:

```bash
BOX_AGENT_RUNTIME_VERSION=X.Y.Z uv run box-agent-build-runtime
BOX_AGENT_RUNTIME_OUTPUT=dist/runtime uv run box-agent-build-runtime
BOX_AGENT_RUNTIME_TARGET=darwin-x64 arch -x86_64 uv run box-agent-build-runtime
```

The older direct script entry remains available for compatibility:

```bash
uv run python scripts/build_runtime.py --target darwin-arm64
```

macOS runtime artifacts are ACP-only (`external_python_sandbox: true`,
`bundled_stable_runtimes: []`). The embedded Python belongs to ACP itself;
stable tool Python/Node are provisioned by the host for the matching target.
Keep Intel and ARM build output directories separate, and install the resulting
archive into an architecture-specific host build workspace rather than replacing
the runtime of an active development client.

### 3.3 Container Deployment Recommendations

We recommend using K8s/Docker environments for Agent deployment. Containerized deployment has the following advantages:

- **Resource Isolation**: Each Agent instance runs in an independent container without interference
- **Elastic Scaling**: Automatically adjust instance count based on load
- **Version Management**: Easy rollback and canary releases
- **Environment Consistency**: Development, testing, and production environments are completely consistent

### 3.4 Resource Limit Configuration

#### 3.4.1 CPU and Memory Limits

To prevent the Agent from consuming excessive CPU/Memory resources and affecting the host, CPU and memory limits must be set:

**Docker Configuration Example**:
```yaml
# docker-compose.yml
services:
  agent:
    image: agent-demo:latest
    deploy:
      resources:
        limits:
          cpus: '2.0'      # Maximum 2 CPU cores
          memory: 2G       # Maximum 2GB memory
        reservations:
          cpus: '0.5'      # Guarantee at least 0.5 cores
          memory: 512M     # Guarantee at least 512MB
```

#### 3.4.2 Agent concurrency and timeout limits

Set runtime-level limits in `~/.box-agent/config/config.yaml` as well as
container limits:

```yaml
max_parallel_tools: 8
parallel_tool_timeout_seconds: 1800
provider_stale_seconds: 300
sub_agent_token_limit: null
sub_agent_batch_synthesis_timeout_seconds: 600
```

CLI and desktop main turns have no total step or direct tool-call limit.
Goal continuation checks its turn count and recorded progress without a time limit.
Old YAML values for `max_steps`, `goal_autopilot_max_seconds`,
`tool_limits.general.max_tool_calls` and `tool_limits.general.final_summary_after_calls`
are ignored. You can remove these keys. Deploy the updated desktop host with
the runtime to remove the host's independent prompt deadline.

After three identical failures for the same tool and arguments, unchanged
retries return `REPEATED_TOOL_FAILURE` without running the operation. The
agent can change arguments, use other tools, or ask the user for information.
A successful tool call or new user input allows another attempt. Valid
calls with no arguments can run repeatedly.

`max_parallel_tools` caps `parallel_safe` calls in one step,
`parallel_tool_timeout_seconds` caps one such parallel batch,
`provider_stale_seconds` bounds how long a provider stream may remain silent,
`sub_agent_token_limit` defaults to `null`, deriving each child's safe input
budget from its actual model; a positive value sets an additional explicit cap.
The batch synthesis setting caps only the tool-free request inferred from `files`.
Setting the last value to `0` disables that extra cap, not the provider timeout.
The inferred batch path also enforces file/count/content limits; see
[Sub-agent Delegation](SUB_AGENT_DELEGATION.md).

Sub-agents and SDK runs with an explicit step limit can make one final summary
request after exhausting their steps. Additional tool calls receive budget
errors. The summary is streamed and saved. An empty summary falls back to the
step-limit notice. In either case, the stop reason remains `max_steps`
(`max_turn_requests` in ACP).

Like Claude Code / Codex, a reply without tool calls ends the turn; no extra model
request asks whether the answer stopped early. The former completion check
(`turn_continuation_judge`) and its `TURN_COMPLETION_CHECK_TIMEOUT` /
`TURN_COMPLETION_INCOMPLETE` error codes are removed. Empty-reply retry, truncation
continuation and capability `completion_checks` are unchanged. Stream checks wake at the
remaining wait deadline even when the activity heartbeat interval is longer; exhausted
stale recovery returns `LLM_PROVIDER_STALE_TIMEOUT`. Standard ACP evaluation derives
its default attempt deadline from the runtime wait/recovery policy and records explicit
shorter deadlines as constrained; see the [evaluation runner](../test_workspace/acp_eval/README.md).
An explicit 180-second attempt can still expire before the default 300-second model wait.

For the subprocess-kernel path of `execute_code`, the optional host preparation check,
environment preparation, and kernel startup each have a separate 60-second limit with phase diagnostics. These stages
are separate from code execution. The execution `timeout` is a wall-clock budget that output
cannot reset; write-guard setup and cleanup have 15 seconds of additional allowance.
Timeout or cancellation discards the busy kernel. After a preparation timeout, inspect or
prepare the managed environment through `local_environment` before retrying.
Tool-limit defaults live only in `box_agent/config.py` and are intentionally
absent from newly generated user configs, so runtime upgrades can update them.
Add only deliberate overrides under `tool_limits:`; inspect effective values
with `box-agent config --json`. Unknown or invalid keys fail configuration
loading instead of silently using a different default.

#### 3.4.3 Disk Limits

Agents may generate large amounts of temporary files and log files, so disk usage needs to be limited:

**Docker Volume Configuration**:
```yaml
# docker-compose.yml
services:
  agent:
    volumes:
      - type: tmpfs
        target: /tmp
        tmpfs:
          size: 1G         # Maximum 1GB for temporary files
      - type: volume
        source: agent-data
        target: /app/data
        volume:
          driver_opts:
            size: 5G       # Maximum 5GB for data volume
```


### 3.5 Linux Account Permission Restrictions

#### 3.5.1 Principle of Least Privilege

**Never run the Agent as root user**, as this poses serious security risks.

**Dockerfile Best Practices**:
```dockerfile
FROM python:3.12-slim

# Install necessary system tools
RUN apt-get update && apt-get install -y \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Create non-privileged user
RUN groupadd -r agent && useradd -r -m -g agent agent

# Set working directory
WORKDIR /app

# Option 1: Clone from Git repository (for public repos)
RUN git clone https://github.com/Raccoon-Office/Box-Agent.git . && \
    chown -R agent:agent /app

# Option 2: Copy code from local (for private deployments)
# COPY --chown=agent:agent . /app

# Switch to non-privileged user before installing dependencies
USER agent

# Sync dependencies using uv
RUN uv sync --locked --python 3.12

# Start the application
CMD ["uv", "run", "box-agent"]
```

#### 3.5.2 File System Permissions

Restrict the Agent to only access necessary directories:

```bash
# Create restricted workspace directory
mkdir -p /app/workspace
chown agent:agent /app/workspace
chmod 750 /app/workspace  # Owner: read/write/execute, Group: read/execute

# Restrict access to sensitive directories
chmod 700 /etc/agent      # Config directory only accessible by owner
chmod 600 /etc/agent/*.yaml  # Config files only readable/writable by owner
```
