# Desktop memory launch and recovery

## MemSense 2.2.3.8 Experience protocol (2026-11-03)

The producer requires Host pipeline `desktop-experience-v2`. Evidence view/version and its nine source-reference fields remain unchanged. Fact proposals use `entities: string[]`; Observation proposals additionally require an explicit `memory_type` (`user_preference`, `round_experience`, or `operation_experience`), `scenario`, `content`, and nonempty `rationale`. Search is by scenario and type; Host hydrates current records and validates supporting Facts before use. There is no remote Entity registration, etag, or Entity save stage. Host-provided names are applicability labels, not authorization or evidence that a Skill was used; version-qualified labels preserve the existing Skill applicability boundary.

The Host persists the original Fact/Observation plan, idempotency keys and expected revisions. Old-pipeline unsent work retires; sent unknown work remains frozen with its original payload instead of being translated/replayed under a new key. Each producer job request declares its pipeline version; Host rejects missing or incompatible versions before claiming or changing work, and the producer also verifies Host responses. Existing evidence provenance, identity, revocation, queue limits, complete-input budgets and payload privacy remain in force. A new frozen runtime must be built, installed and restarted before this behavior is live.

The desktop host selects the package's fixed cloud/local mode. For a cloud process it supplies `BOX_AGENT_MEMORY_MODE=desktop`, `BOX_AGENT_MEMORY_BOOTSTRAP_FILE` and `BOX_AGENT_MEMORY_IDENTITY_EPOCH`. These are private launch metadata, not model/tool parameters. Shared YAML may keep `enable_memory: false` for older runtime compatibility.

The shared config loader applies `desktop_memory.launch.desktop_launch_agent` before constructing a memory manager. A valid native grant enables the desktop backend and disables local extraction; it does not read or wait for the bootstrap file. Invalid native metadata disables memory without falling back to local memory. The capability consumes those environment variables and keeps a process-private copy for reloads, so shells, MCP servers and tools do not inherit the bootstrap location.

ACP initialize advertises `_meta.desktop_memory` with `protocol_version: 2`, `backend: desktop`, `enabled`, and `attempt_log_v1: true`. Hosts must validate the current process and lease as well as this capability before publishing the cloud route. The response contains no launch path, epoch or credentials.

Before context loading, the desktop runtime appends and flushes an ignorable `memory/desktop-attempt` extension in the existing canonical Session Log. It stores only a hashed turn key and original timestamp. Recovered attempts send `require_existing: true`: the host restores an existing binding, or records unavailable if the first attempt never reached it. This prevents bootstrap delays or migration completion from retroactively making an old turn learnable. Failure to persist the attempt skips memory for that turn; it never sends an unprotected context. Temporary programmatic sessions without a Session Log keep only an in-process attempt set and have no cross-process recovery guarantee.

The persisted attempt lookup caches at most 5,000 keys and scans matching events in the canonical log for an older evicted key, without copying unrelated event payloads; the cache limit does not disable new turns. The original timestamp and `require_existing` survive cache eviction and process restart. Temporary sessions without a log retain their attempts in memory for their lifetime, since there is no durable source to consult after eviction.

## Evidence and background Experience production

The runtime can hand off bounded, redacted views of the current turn's canonical Session Log with its QA through the native control capability. Missing evidence permits ordinary QA but cannot produce an evidence-backed Experience. A `durable_unknown` receipt is not confirmation that QA was saved; the host retains the original input for reconciliation.

QA user/assistant text and evidence use the same credential filter. Recognized credential assignments (including Chinese labels, fullwidth colons, prefixed environment names, escaped JSON and nested fields), password/user CLI arguments, authentication/cookie headers, private keys, known token formats and password-bearing URLs cause the entire suspect string or field value to be omitted. URL userinfo is scanned without overlapping username/password quantifiers, so colon-heavy input takes linear time. Ordinary `key`, `cache_key`, `primary_key`, `total_token` fields and prose mentioning "Bearer token" are retained. Hashes describe the filtered view. This does not identify arbitrary unlabeled secrets; hosts must still treat handoff data as private. Canonical Session Log and foreground model input stay intact.

If either QA side is replaced in full, handoff returns the local-only `skipped_redacted` state without sending QA or evidence to the host. The runtime closes the turn, records only that state and does not trigger Experience production for this handoff. Tool evidence still filters individual suspect values before hashing; safe QA can carry those filtered views. Previously pending host jobs may still reconcile independently.

Filtering applies to new handoffs and does not scrub previously accepted host material. If an existing event has a different frozen payload, the host must retain its original reconciliation contract; do not replace it or mint a new event to bypass an idempotency conflict.

User evidence must exactly match the original text or a verified framework wrapper. For first or changed connector snapshots, both cursor selection and capture reconstruct the expected content from the event's separate trusted `host_connector_status` field using the shared connector formatter. They never infer host metadata from user-authored tags or use substring matching. This also covers unavailable snapshots, trailing whitespace, active goals, and image messages persisted before memory refresh. Only the original user text enters the evidence view; removing a host/framework wrapper marks it as `coverage: excerpt` with `excerpt_limit: 4096`, which the existing host evidence contract accepts.

ACP input-context projection follows the same rule: `input_context.userRequest` remains the original QA user text, while selected documents, Appshot, conversation references and prepared files remain model context. The Host can recognize a complete original-user view by comparing its exact decoded content with the SHA-256 it freezes from the received QA user text. This does not upgrade the whole canonical projected message to full coverage. Truncated, redacted, malformed or reference-only text cannot authorize a user preference.

For a prepared-file-only turn the original user text remains empty. The native control handoff additionally carries `input_facts: {files: [{name, size, mimeType?}], omitted_files}` derived only from accepted normalized file references. It contains at most 20 summaries from at most 520 accepted files and at most 64 KiB; local paths, URIs, titles and file bodies are not copied into these facts. A path-shaped display name is reduced to its basename. Sensitive metadata skips the whole new handoff. Empty-user QA requires captured canonical evidence with an exact empty user view and a completed nonempty answer. Operation experience still requires successful tool evidence; file contents and default analysis wording do not become a user preference. Inputs without prepared files, including Appshot-only turns with no user text, retain their previous learning behavior. The cloud QA content shape remains `{user, assistant}`; these extra facts are Host-owned local context for experience processing.

System-prompt preload requests `recall: {recent_days: 3, experience_limit: 0}` so the first model request can use an available snapshot while the Host refreshes it in the background. Other context loads request up to three related experiences. The Host executes the bounded data request and returns structured sections. Optional `truncated`, `original_length` (Unicode code points), and `continuation` metadata describe Host-side excerpts without granting read/write authority. Agent formatting marks those excerpts explicitly and exposes continuation parameters as locating data within the same model-input budget, including versioned legacy entry references. Agent retains final selection and budgeting. File-only input leaves the recall query empty instead of inventing user intent. These additions require the paired Host implementation; source tests alone do not establish compatibility with an older installed Host or runtime.

For eligible online cloud sessions, `ExperienceRuntime` uses the control-only `experience/job` operation to claim work, obtain a host-frozen model input, submit a proposal and advance persistence. Model generation runs in the background without tools or changes to the main conversation history. It has a 30-second timeout and a capped output budget. The host validates evidence and proposals, owns durable leases and idempotency, and saves Fact and Observation records. Box-Agent never writes those records directly to an external database. An uncertain persistence result stops advancement for that activation; later activations resume the host-owned state rather than inventing a replacement plan. An empty supported proposal may finish with no candidate.

Transient proxy failures schedule a bounded-backoff scan. If a claim response is unknown, the scan waits for the Host lease to expire; a new foreground turn can scan earlier without cancelling that recovery. An unknown proposal or persistence result is not reported as a model failure and does not trigger an automatic replay of the write.

Hosts must implement the named proxy operations and enforce identity, session, read-visibility and write-protection boundaries. Backend deployment, authorization policy and product rollout remain the host's responsibility. The default local backend does not require this service.

## Diagnostics and revocation

ACP and CLI record desktop turns in the session trace at the default log level. Trace events include user input, the messages and memory supplied to the model, and tool arguments and results. Background Experience calls scheduled during refresh or QA handoff inherit the session writer. Look for a request with `call_kind: memory_experience` and the job's event ID as its `turn_id`, then match its response by `llm_call_id`. Run logs and provider debug logs follow their normal level, preview and full-payload settings. Credential filtering applies to diagnostic output. On POSIX, the run log directory, new trace directories
and detailed log files are restricted to their owner. On Windows, the writer checks the file's inherited access
list before adding details. Existing shared files are skipped because another
reader may already have them open. Desktop stderr carries event metadata so
hosts can record it independently of the detailed files.

Desktop preload fills the memory content in the model request's system message. The `cloud` source shares the direct MemSense template and fills its long-term memory, user profile, user-maintained memory, and recent date-summary sections from `automatic`, `profile`, `user_items`, and `dates`. Only sections with content are rendered. Empty, failed, or stale `user_items` are omitted without affecting the other sections. Recalled experiences remain available through on-demand search. Legacy read-only memory uses the default template.

A cloud conversation pins the first available Host snapshot for its authorized scope. Later turns reuse that snapshot across midnight, history compaction, and reopening the session. Start a new conversation to pick up a profile edit or newly listed entries. Older session logs capture a fresh baseline on first use after upgrade. Legacy read-only memory continues to load a snapshot each local calendar day.

If a previously visible section disappears, or a user-maintained entry is removed or its excerpt changes, the next turn rebuilds the snapshot from the currently visible content. An entry can also leave the Host's bounded list when other entries displace it. When the Host supplies plain text or references that cannot be matched to each excerpt, a change to the managed section's text triggers the same rebuild.

The summary excludes automatic memory. Each real user turn still calls the Host context endpoint for authorization. When the current scope cannot be verified or authorization is rejected, the default template keeps the rules and renders empty memory content. If preload exceeds the available budget, the active template keeps its rules and omits the body for that request. Utility sessions keep memory tools, extraction and persistence disabled.

Unknown model aliases retain the conservative UTF-8 byte bound; preload reduction and full-read rejection emit payload-free budget diagnostics. A late `TURN_REVOKED` affects only the matching binding, while identity/session revocation remains global. Failed visibility control requests are logged without raw errors. Full handoff queues skip QA explicitly and use a separate bounded close allowance; if that allowance is also full, a diagnostic records the unconfirmed close and host idle expiry remains the fallback. Background scans back off between pages/stages, continue remaining pages in bounded delayed batches, and stop on unknown states. YAML alone cannot enable desktop memory without native launch metadata.

A Host `MEMORY_SESSION_RETIRED` rejection clears the session's preload and read qualifications. The Host also uses that code when an Experience job's source session is retired; since the response does not distinguish the two cases, this rejection conservatively clears memory for the current turn. After a full batch of three Experience claims, the producer schedules a bounded delayed scan even when every claim returned a job; unknown outcomes still stop advancement.

## Core-read context recovery

Ordinary requests retain the shared model-token budget, including long first
messages when online memory is enabled. The conservative UTF-8 bound applies to
optional preload reduction and core-read admission, not to ordinary dispatch.
Only an actual `CORE_CONTEXT_TOO_LARGE` admission failure requests one shared
compaction attempt per turn. That recovery signal is consumed before reprojecting;
the model can receive the failed tool result even if the conservative bound still
does not fit. A subsequent explicit read is checked again before it can qualify
a write. Further read failures do not repeatedly force compaction in the same turn.
Turn reset clears recovery state; unavailable core reads do not request recovery.
Compaction reserves room for projected request-only input and treats additional
headroom as a summary target. Once the rebuilt history fits its budget, the loop
rechecks the complete ordinary request at the original model input limit.
Request-only input and capability guards still apply.
Budget serialization excludes the persisted `host_connector_status` metadata;
snapshots projected into message content remain counted, including after recovery.

Image content uses the shared pixel-token charge instead of base64 byte length;
the image transport-size preflight remains authoritative for wire size. Full
read delivery, successful-response qualification, revocation, protected entries
and revision checks are unchanged. An oversized new read still fails explicitly,
with guidance that a combined context overflow does not establish an oversized
memory file. No tool or write is automatically replayed.

## Verification boundary

Focused checks: `uv run pytest tests/test_desktop_memory_launch.py tests/test_desktop_memory_attempts.py tests/test_desktop_memory_backend.py tests/test_desktop_memory_inputs.py tests/test_desktop_memory_transport.py tests/test_desktop_memory_visibility.py tests/test_desktop_memory_evidence.py tests/test_desktop_memory_experience.py tests/test_desktop_memory_windows_files.py tests/test_cli_config.py -q`.

POSIX bootstrap checks cover ownership, permissions and links; Windows uses handle-bound private-ACL checks. Portable Win32 test doubles and conditionally skipped native tests do not establish Windows machine acceptance. Source tests do not establish that a packaged desktop runtime was built, installed, restarted, or used by a fresh live task, or that an external host/backend deployment passed end-to-end acceptance.
