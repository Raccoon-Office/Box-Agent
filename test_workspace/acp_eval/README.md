# Offline ACP evaluation capture

`acp-eval` runs the existing Box-Agent ACP server without changing Box-Agent
code. Each selected dataset case is captured as a self-contained
`box-agent-acp-eval/v1` evidence package for post-run diagnosis.

### Disk admission and storage failures

The standard `test_workspace/run_acp_eval.py` entry checks for 2 GiB of free disk
space before refreshing authentication, creating outputs or starting an Agent.
Each attempt checks again on the output filesystem before copying inputs or
starting ACP. Both entries accept `--min-free-disk-mb` (MiB, default 2048).
Use a lower value only for controlled small runs; 2 GiB is an admission floor,
not an estimate that every task will fit.

A rejected attempt has disposition `resource_blocked` and a structured
`infrastructure_error`; it does not increment `acp_failed`. An ENOSPC/EDQUOT
capture or indexing failure stops queued work in the same batch. In-flight
attempts finish cleanup and preserve their existing evidence. Summary counts
include `infrastructure_errors` and `resource_blocked` when present. These are
execution/capture failures, not task-quality scores.

The storage stop interrupts rate-limit cooldown waits and is checked again
before an attempt starts. Storage exhaustion takes precedence over an earlier
diagnostic I/O error, so a failed error-log write cannot hide ENOSPC/EDQUOT.

Process-event logging is best effort after its first I/O error so a full disk
cannot prevent TERM/KILL and process reaping. The error still marks capture
incomplete. Each active attempt and batch holds 1 MiB of real temporary disk
blocks, released before writing final status JSON. Atomic JSON failures remove
their own temporary file while preserving the previous document. This improves
failure reporting but cannot guarantee writes if another process consumes the
released space. Agent Session Log persistence remains required and unchanged.

## Setup and commands

Prepare both the Box-Agent runtime and this standalone runner from the repository
root:

```bash
uv sync
uv sync --project test_workspace/acp_eval
```

Run a local full JSONL dataset (the dataset and its input files are not committed):

```bash
uv run --project test_workspace/acp_eval acp-eval \
  --repo-root . \
  --dataset test_workspace/inputs/hermes_antilia_v2/dataset.jsonl \
  --run-dir test_workspace/outputs/260821-acp \
  --parallelism 4
```

Omitting `--timeout-seconds` resolves the runtime's effective model wait and stale
recovery policy using the tested repository's interpreter and config. The attempt
deadline is `max(2700, (max_stale_recoveries + 2) * provider_stale_seconds + 60)`.
This allows one main request with recovery, one completion check and startup/transport
allowance; it is not a guarantee that an arbitrary multi-step tool task will fit.
The deadline covers ACP initialization through the prompt result; shutdown and
evidence finalization happen afterward.
Explicit shorter deadlines are retained, warned as `constrained`, and recorded in
`timeout_budget` in the manifest, summary and attempt. An unavailable policy probe
is labeled `unavailable`; no model wait is invented. Only the resolved wait is frozen
in the child environment; the parent environment and user config are not changed.

Deadline handling covers protocol reads and writes. `timeout_details` identifies
the outer deadline and protocol phase; late replies do not replace that timeout.
Without a final reply, the sent prompt supplies `turn_id` with `turn_id_source=request`.
Budget changes require a new immutable attempt instead of reusing the old result.

### Provider 429 cooldown

The default policy is `--rate-limit-retries 2 --rate-limit-backoff-seconds 120`.
Only an explicitly retryable LLM-provider HTTP 429 with complete capture and no tool
calls, permission requests or displayed answer is replayed. Each retry creates a
new workspace, upstream session and immutable attempt. Other errors, timeouts and
quality failures are not retried; use `--rate-limit-retries 0` to disable replay.
ACP's synthetic `Error: ...` notice alone is not a displayed model answer. The
notice must exactly match the captured fatal error, with one provider request,
one explicitly empty partial response, a matching turn error, and no successful
LLM response. Missing or conflicting evidence prevents replay; raw output is
preserved unchanged.

Workers in one batch share an exponential cooldown (120, 240, ... seconds, capped
at 600). Waiting and all attempts share the original case deadline. Each attempt's
`timeout_budget` records its remaining allowance; `evaluation_timeout_budget`
retains the initial total. Collection/shutdown finalization remains outside the
ACP exchange deadline. SDK retries are still inside each attempt. The cooldown
does not coordinate separate processes or remove server-side quotas.

Repeated 429s exhaust the configured retry limit and stop queued cases with
`deferred_rate_limit`; unsafe-to-replay 429s also stop new cases. In-flight work
finishes collecting. `cases/<id>/retry-history.json` records all attempts, waiting,
elapsed time and stop reason. Summary `initial_attempt_counts` and `attempt_counts`
describe the current invocation's first/all attempts, while existing final case
counts retain their meaning. A recovered final success never replaces the first
failure; quality/cost analysis must include every immutable attempt/session.
Model comparisons require matching initial budgets and retry policies.

Run an exact subset by repeating `--case-id`:

```bash
uv run --project test_workspace/acp_eval acp-eval \
  --repo-root . \
  --dataset test_workspace/inputs/hermes_antilia_v2/dataset.jsonl \
  --run-dir test_workspace/outputs/260821-acp \
  --case-id Q5 \
  --case-id Q36
```

By default, a case whose latest attempt has a terminal manifest is skipped only
when its stored case fingerprint exactly matches the current record and input
bytes, and when its stored producing runtime has the same comparable Python
version/implementation, Box-Agent version, and Box-Agent Git commit. The stored
model configuration digest must also match the requested model, token limit,
and complete binding/routing configuration. If any
runtime identity source is unavailable, resume is conservative and executes a
new attempt. Changing the query, any other record field, an input path, or an
input file's bytes also creates a new immutable attempt automatically. Request
a new attempt even when the fingerprint and runtime are unchanged with:

```bash
uv run --project test_workspace/acp_eval acp-eval \
  --repo-root . \
  --dataset test_workspace/inputs/hermes_antilia_v2/dataset.jsonl \
  --run-dir test_workspace/outputs/260821-acp \
  --case-id Q36 \
  --retry-terminal
```

The dataset is newline-delimited JSON. Every non-empty line must be an object
with a direct-directory `id`, a non-empty string `query`, and an `input_files`
list. Input paths are relative to the dataset directory and must resolve to
regular files inside it. The runner validates the complete dataset and exact
case selection before creating a run directory.

Each staged input is included in `session/prompt` as a standard ACP
`resource_link` with its session-local URI, original filename, MIME type and byte
size. A separate text block lists the same session-local attachment paths for
older ACP implementations that only consume text blocks. The first text block
retains the original query verbatim. Attachment bytes are unchanged, their
hashes remain in the input snapshot, and staging does not add external allowed
directories. Cases without input files retain their single query text block.

Cases may explicitly provide these ACP metadata fields:

- `session_meta.deep_think`: a boolean forwarded to `session/new` metadata.
- `prompt_meta.auto_approve_plan`: a boolean forwarded to `session/prompt` metadata.
- `prompt_meta.selected_skill_names`: a list of non-empty skill-name strings.
- `session_allowed_directories`: a list of absolute paths added to the session's
  existing `filesystem_policy.allowed_directories`.

For example, `"session_meta": {"deep_think": true}` requests the host's existing
thinking mode without changing the case query. Unsupported metadata keys and
incorrect types are rejected before execution. The original record, including
metadata, remains in `input.json` and participates in the case fingerprint.
Omitting these fields preserves the default thinking mode, filesystem policy,
and client capabilities. The runner retains its own session/turn IDs, workspace
cwd, and default permission mode; permission requests are still cancelled.
Plan approval metadata does not approve tool permission requests.

When no legacy `output/` directory exists, artifact inventory lists the files
named by cwd-relative ACP artifact events without treating staged inputs as outputs.

## v1 evidence layout

```text
test_workspace/outputs/<evaluation>/
├── manifest.json
├── summary.json
└── cases/<case-id>/
    ├── input.json
    ├── latest.json
    └── attempts/<attempt-id>/
        ├── manifest.json
        ├── workspace/
        ├── protocol.jsonl
        ├── acp-stdin.raw
        ├── acp-stdout.raw
        ├── stderr.log
        ├── process.jsonl
        ├── agent/*.jsonl
        ├── assistant.txt
        ├── run.json
        ├── files-before.json
        ├── files-after.json
        ├── artifacts.json
        ├── completeness.json
        ├── effect_evaluation.json  # optional validated effect result or service error
        └── effect_response.json    # original parsed service response, kept for audit
```

`latest.json` atomically points to the latest attempt using its ID and a path
relative to the case directory. Attempts are never overwritten or appended by
a retry. `summary.json` separates ACP outcome from collection completeness and
reports `error`, `timeout`, and `warning` stderr counts.

The root manifest stores a deterministic dataset fingerprint. Every attempt's
`run.json` stores its case fingerprint, comprising the canonical JSON record
hash plus the SHA-256 and relative path of every referenced input file. The
attempt fingerprint is derived from `files-before.json`, so its input hashes
describe the bytes actually copied into the evaluated workspace. If those
hashes differ from the source fingerprint computed before execution, the
attempt is preserved as `corrupt`, the mismatch is explicit in `run.json` and
`completeness.json`, and `latest.json` is not advanced. Resume never trusts
record IDs alone. An unsafe `latest.json`, a traversal, or a symlink in the
case/attempt index is reported as an indexing failure and is not followed.

The root manifest, summary, every per-case summary entry, and each indexed
attempt's `run.json` also retain the producing Python executable, version and
implementation plus the Box-Agent package version and Git commit. Per-case
runtime fields remain the attempt's producing identity even when the current
batch invocation uses a different executable. If version metadata or Git is
unavailable, the value is `null` and its adjacent status is `unavailable`; the
runner does not invent an identity. These fields remain usable after the
evaluation directory is copied away from the source checkout.

There is deliberately no compatibility layer for older evaluation layouts.
Delete obsolete output directories and rerun them with this runner.

## Optional synchronous effect evaluation

Set `BOX_AGENT_EFFECT_EVAL_URL` or pass `--effect-eval-url` to call an
independently running agents-eval service after each newly executed Case has
already reached its original terminal state:

```bash
BOX_AGENT_EFFECT_EVAL_URL=http://127.0.0.1:8766 \
uv run --project test_workspace/acp_eval acp-eval \
  --repo-root . \
  --dataset test_workspace/inputs/smoke_test/dataset.jsonl \
  --run-dir test_workspace/outputs/260826-effect \
  --effect-eval-timeout-seconds 180
```

Only the absolute Attempt path, Case ID, Attempt ID, and optional dataset
`benchmark_case_id` are sent to the local service. No Judge credentials are
accepted or forwarded by this runner. A service failure is recorded separately
and never changes the ACP or evidence-completeness outcome.

The optional `--model` and `--model-max-tokens` flags bind the tested model on
every ACP `session/new`. They select the product model under test; they do not
configure or expose the independent agents-eval Judge model.

## Diagnostic interpretation and data sensitivity

Raw files are evidence, not sanitized exports. `acp-stdin.raw`,
`acp-stdout.raw`, `protocol.jsonl`, Agent traces, stderr, prompts, tool
arguments, model output, and copied workspace files can contain credentials,
private data, or other sensitive content. Store and share an evaluation
directory only within the trusted network and according to the source data's
handling requirements.

`process_exit_code` and `acp_status` describe different facts. In particular,
an exit code of `-15` can mean that the capture runner sent SIGTERM after it had
already received the final ACP response; `-15` alone does not make the ACP task
a failure. Inspect `process.jsonl` for the signal initiator and reason.

`completeness.json` assesses whether emitted evidence was captured reliably. It
does not judge the Agent's reasoning, answer, or artifacts. Provider-internal
retries and cleanup steps that Box-Agent never emits remain unsupported rather
than being reconstructed.

Model selection, token limits and the complete model-binding/routing configuration are frozen and hashed as `model_config_sha256` before execution. Resume requires this producing-attempt identity to match as well as the existing input/runtime fingerprints. Changed settings or legacy attempts without that identity create a new attempt; prior attempt files are preserved.

Effect responses with explicit mismatched case or attempt identifiers become a separate `service_error` without promoting scores or changing the original ACP/completeness result. The original parsed response remains in `effect_response.json`.
