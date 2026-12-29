# Thinking and endpoint compatibility

The session decides whether the Agent should request thinking. The provider
adapter translates that choice into the model's API dialect. A child Agent
inherits its parent's current choice in both ordinary delegation and batch file
synthesis. Changing the parent setting between turns also changes subsequent
children; standalone `SubAgentTool` callers can pass `thinking_enabled` explicitly.

Utility calls, including image inspection, long-page summaries and the
continuation judge, continue to request `thinking_enabled=False`. They use the
same provider adapter, so endpoint compatibility applies to them too.

## Unified hosted model selection

### ACP requests

Check the runtime's `initialize` response for `_meta.raccoonThinking.protocolVersion: 1`
(session binding) and `_meta.promptThinking.protocolVersion: 1` (per-turn changes).
For runtimes without per-turn support, change preferences through `session/resume`.

`session/new`, `session/load`, `session/resume` and `session/prompt` accept
`_meta.llmBinding` and at most one of `raccoonThinkingLevel` or `reasoningEffort`.
A prompt can set either the binding or the preference alone, or both together.
For example, `"_meta": {"raccoonThinkingLevel": "level_3"}` changes only the level.
An explicit preference replaces the other field. Later prompts inherit it when omitted.

| Target | Explicit prompt preference | Legacy new, load and resume |
| --- | --- | --- |
| Managed gateway model | `raccoonThinkingLevel` | Also accepts a saved native effort, which the gateway filters |
| Gateway model with missing or invalid capability | `raccoonThinkingLevel` | Also accepts a saved native effort without enabling it |
| Unmanaged gateway model | `reasoningEffort` | Also accepts a saved hosted level without sending it |
| Native endpoint outside the gateway | `reasoningEffort` | Rejects hosted levels |

Invalid values (including null), conflicting fields and incompatible choices return
`-32602` before turn acceptance, connector updates or preference changes. Retry
with corrected parameters and the same turn ID. A prompt with `historyEdit`
ignores model and effort selections and reuses the committed session configuration.

### Provider behavior

The desktop supplies `models[].params.raccoon_thinking` as `raccoonThinkingModels`
in the authenticated profile. Box-Agent recognizes a gateway by its hosted catalog
or configured origin (`xiaohuanxiong.com` and subdomains, `RACCOON_PRIVATE_OFFICE_URL`
or local gateway). The HTTP field is `raccoon_thinking_level` (`off` or `level_1`
through `level_5`). Native controls are filtered on managed and unknown gateway routes.

- **Managed, supported.** Use the saved level regardless of sparse display levels.
  When thinking cannot be disabled, send `level_1` for `off` without overwriting
  the preference. Utility and summary calls use the disabled or minimum policy.
- **Managed, unsupported.** Requires `supported=false`, `can_disable=true` and
  `default_level=off`. Send `off` when disabled. Save other choices without sending
  a level until a supported model is selected.
- **Unmanaged.** Requires `managed=false`, `supported=false`, `can_disable=false`,
  empty `display_levels` and no `default_level`. Use native behavior, including
  provider-specific Fast handling. Switching from a hosted model without a new
  choice uses the native disabled/default policy.
- **Missing or invalid capability.** Only the main request can forward a level
  explicitly selected for this hosted provider, endpoint and model. Budget,
  routing pool and same-route revision changes preserve that selection.
  For cloud automatic selection, a level bound at session creation or resume
  follows the selected builtin model within the same gateway and unchanged
  set of candidates. Both models must belong to that set. Manual switches to
  another model, child requests and auxiliary calls cannot use this fallback.

A valid managed entry may omit `managed` for compatibility. A non-boolean value
is invalid. Valid profile capabilities apply until refreshed. Profile credentials,
endpoint and limits still apply. The backend owns native translation and needs
matching LiteLLM support. Local checks do not establish deployment or acceptance.

### Switching and recovery

In a live session, a smaller target waits for [context preflight](CONTEXT_COMPRESSION.md).
The current model prepares history. The target and its preference commit together,
including for delegation and batch file synthesis in that turn.

- A local policy reply keeps the choice pending until the next ordinary request,
  including automatic continuation after a late device result. History edits leave
  it pending. A new immediate selection supersedes it, including on a local reply.
- A prompt omitting the binding uses the pending target. Updating its budget
  or routing options preserves its level. Selecting a different model without
  specifying a level uses the committed preference. If the replacement fails
  preflight, the original pending choice remains available for the next prompt.
  Rejecting the pending target itself clears its binding. Cloud prompts that
  explicitly retry the same automatic pool on the same gateway can still use
  the level accepted at resume. Omitting the binding uses the committed model
  and preference.
- Explicitly reselecting the active binding, including the implicit default with
  its original limits, keeps the active preference unless overridden. A rejected
  switch keeps the previous model and preference.
- Cancelling during prompt preparation leaves the committed model and thinking
  preference unchanged, including when the prompt only changes the level.
- Cancelling preflight preserves previously accepted choices across runtime
  replacement. A choice first supplied on the cancelled prompt is discarded.
  If the previous profile's safe input budget has decreased, treat that route
  as unavailable for the pending switch and use the verified target directly.
  Pending switches prevent ordinary idle cleanup.
- Host `session/resume` and `session/load` use the host's preferences. An explicit
  binding wins over a pending target, which wins over the default. Only a committed
  binding change transfers idle recovery to Box-Agent. Preference updates, staging,
  cancellation and rejection preserve `idleSessionResume`. When enabled, the next
  prompt after idle cleanup returns `SESSION_RESUME_REQUIRED`.

After ordinary idle cleanup or process restart, a host restore binds the
validated target directly. The next request uses that route for ordinary
bounded compaction. A direct prompt from a legacy host can still wake the
original session before applying a model change.

On internal wake, preserve the preference and its origin. Reopening a current
or pending profile requires the same provider and normalized endpoint, even if
the revision was recovered. With live state or an idle snapshot, a newly selected
profile must match the requested ID and revision exactly. Initial binding,
including a log reopened after process restart without a snapshot, allows legacy
recovery on a single unambiguous route.

When a pending profile revision is replaced on the same route, preflight uses
the smaller of the host window and the replacement's explicit window for the
selected model. An explicit replacement `maxTokens` also caps the saved output
allowance for that model. If the replacement omits the window or declares it for another
model, supply an updated `llmBinding` with the current `profileRevision`.
The rejected request leaves the active and pending choices unchanged.

Automatic routing limits the current model's candidate window and output
allowance to the effective session limits before checking capacity or cloning
a client. A smaller candidate or task output cap still applies. Other models
keep their own limits.

A prompt validates the target summary route before accepting the turn, even
when the new input budget is equal or larger. If no candidate can serve the
route, ACP returns `-32602` without creating an implicit session, binding the
turn ID, recording input, or changing connectors, idle recovery ownership,
model choices or thinking preferences. Retry with the corrected binding and
the same turn ID.

If the original route is unavailable, an ordinary prompt may restore directly
onto an explicit target or, when omitted, a verified pending target. That target
stays bound if ordinary preflight fails or is cancelled. Cancelling lookup preserves
the snapshot. History edits require the original route. An unverifiable required
route returns `-32602` before sending history or accepting the turn.

During wake or profile lookup, concurrent restores of the same session return
`SESSION_BUSY` (`-32010`) across UUID and legacy `acp-v1-` handles. A successful
restore invalidates the old idle snapshot. A failed restore preserves it.
For clients skipping `session/new`, Box-Agent validates before creating a log,
reuses the resolved default profile and reserves the original handle through
creation. Cancellation still works, duplicate prompts return `SESSION_BUSY`,
and other sessions remain available.

## Native host selection

The optional ACP field `_meta.reasoningEffort` accepts
`fast`, `low`, `medium`, `high`, `xhigh`, or `max`. Invalid values fail validation.
At session binding, this field takes precedence over `deepThink`. Omission keeps
the legacy boolean behavior. It is independent of `executionProfile`.

The session owns an isolated provider view. Model rebinding and child model
clones preserve the choice without modifying process defaults. Calls that
explicitly disable thinking (such as summaries) retain their existing policy.

Choosing `low` enables thinking on the main request. The OpenAI-compatible
adapter sends `reasoning_effort: "low"` and enables any native thinking switch
it normally uses for that model. Expose this choice for endpoints that accept
the parameter.

| Provider dialect | Translation |
| --- | --- |
| OpenAI-compatible, including SenseNova | Forward the selected effort exactly; `fast` uses the existing disabled-thinking policy. GPT-6 Astra / GPT-6.1 Sol/Terra fast calls use `low`. |
| Kimi K3, GLM-5.2/5.3 | Medium/high use `high`; xhigh/max use `max`; fast keeps the existing dialect. |
| DeepSeek V4 family | Medium/high/xhigh use `high`; max uses `max`; fast disables native thinking. |
| Gemini | Medium uses `medium`; higher settings use `high`; fast retains its model-specific policy. |
| Qwen, Doubao, older DeepSeek | Retain their native on/off controls. |
| Anthropic manual-thinking models | Low through max use native thinking budgets of 2,000 / 4,000 / 8,000 / 16,000 / 32,000 tokens, adjusted to fit each request as described below. Fast omits thinking. |

Claude Opus 4.7/4.8 use `thinking.type=adaptive` plus `output_config.effort`
for explicit non-Fast native selections. Fast, omitted choices, and utilities
preserve their previous default request. GPT-4.1 and other non-reasoning GPT-4/
GPT-3.5 families omit native effort even when an old host supplies a preference.
See [Anthropic effort](https://platform.claude.com/docs/en/build-with-claude/effort).

[Anthropic manual thinking](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/configuration)
requires a budget of at least 1,024 tokens and strictly less than `max_tokens`.
Box-Agent keeps the requested output cap and adjusts only the current request.

- Up to 1,024 tokens, omit manual thinking so the full cap is available for the answer.
- From 1,025 to 2,047 tokens, use 1,024 for the thinking budget. At 1,651 tokens
  this leaves at least 627 for the answer. Very small caps can still truncate it.
- At 2,048 tokens or more, reserve at least 1,024 tokens or 25% of the cap,
  whichever is larger, for the answer. At 8,192 tokens, xhigh/max use a thinking
  budget of 6,144. At 12,288, they use 9,216.

GLM-5.2 fast and utility requests retain the legacy disabled-thinking dialect:
no effort field by default, or the existing SenseNova policy when the model is
explicitly opted into that dialect through `BOX_AGENT_SENSENOVA_MODEL_PREFIXES`.
In the latter case, `reasoning_effort_when_disabled: low` remains effective even
when the session has an explicit effort.

Several host choices can map to the same native level.
OpenAI-compatible gateways that reject an explicit effort return the provider
error; there is no hidden retry at another level. On 2026-11-09, a rebuilt
1.0.0 darwin-arm64 runtime installed in the raccoon-lab development client
completed live requests at all five levels using `sn-sensenova-6-8-flash-lite-p`.
Switching the same conversation to `sn-sensenova-6-8-flash-p` at `max` also
completed, with the runtime reporting the new actual model. A separate local
HTTP fixture verified the packaged runtime's exact outbound effort values.
These checks establish request acceptance, not distinct server-side compute
budgets or task-quality differences. Other model gateways were not live-tested.
Existing GPT-6 Sol/Luna Chat Completions function-tool restrictions remain in place.

References: [OpenAI reasoning](https://developers.openai.com/api/docs/guides/reasoning),
[Kimi K3](https://platform.kimi.ai/docs/guide/kimi-k3-quickstart),
[GLM thinking](https://docs.z.ai/guides/capabilities/thinking),
[DeepSeek thinking](https://api-docs.deepseek.com/guides/thinking_mode/).

## Legacy enabled thinking effort


For OpenAI-compatible requests, enabling thinking selects `reasoning_effort: "max"`
only for these documented model families:

| Models | Official reference |
| --- | --- |
| Kimi K3, Kimi K3.1 Pro (including Highspeed) | [K3](https://platform.kimi.ai/docs/guide/kimi-k3-quickstart), [K3.1 Pro](https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart) |
| GPT-5.6 / GPT-5.6 Sol, Terra, Luna | [Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol), [Terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra), [Luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna) |
| GPT-6 Astra, Sol, Luna; GPT-6.1 Sol, Terra | [GPT-6 guide](https://developers.openai.com/api/docs/guides/latest-model) |
| GLM-5.2, GLM-5.3 (including Flash) | [Z.ai deep thinking](https://docs.z.ai/guides/capabilities/thinking) |
| DeepSeek V4 Pro, V4 Flash, V4.1 Flash, `deepseek-flash` | [DeepSeek thinking mode](https://api-docs.deepseek.com/guides/thinking_mode/) |
| SenseNova 6.8 Flash Lite | [SenseNova API documentation](https://platform.sensenova.cn/docs) |

DeepSeek retains its existing gateway `extra_body.thinking` control and adds the
top-level effort only when thinking is enabled. Disabling thinking retains each
model's existing behavior. In particular, Kimi K3 and GLM-5.3 still use `low`,
and GPT-6 Sol/Luna requests with function tools still force `none` on both paths.

Gemini, older models and unknown model names retain their existing mappings.
Qwen and Doubao retain their existing thinking switches. Anthropic legacy manual-thinking models retain their native budget; supported
adaptive models use the model-specific path described above.

`max` is intended for demanding tasks and can increase latency and token usage.
[OpenAI recommends evaluating the tradeoff](https://developers.openai.com/api/docs/guides/deployment-checklist)
before adopting it for a workload. These model declarations do not prove that a
third-party gateway accepts or forwards the value. This change does not add
Responses API support: official GPT-6 Astra and GPT-6.1 Sol/Terra require
Responses for tool calling; GPT-6 Sol/Luna require it for reasoning with tools.

## Endpoints that reject `none`

Some OpenAI-compatible endpoints accept only `low`, `medium` and `high` for
`reasoning_effort`. For a model dialect that normally sends `none` when thinking
is disabled, set this optional **root-level** key in that endpoint's
`config/config.yaml`:

```yaml
reasoning_effort_when_disabled: low
```

Keep the existing endpoint, model and credentials in that file. For an isolated
runtime, edit the configuration under its own `BOX_AGENT_HOME`.

| Value | Effect when the model dialect normally sends `none` |
| --- | --- |
| omitted or `null` | Use the provider default: `low` for the exact deployed model noted below, otherwise `none`. |
| `none` | Explicitly retain `none`. |
| `low` | Send `low` instead. This reduces reasoning; it does **not** guarantee reasoning is disabled. |

Other values fail configuration validation. This option affects the existing
SenseNova and eligible Gemini `none` mappings. It does not force a reasoning
field onto other models or alter their native thinking controls. Requests with
thinking enabled use the model-specific mapping above, including `max` for
SenseNova 6.8 Flash Lite and `high` for other SenseNova model names.
Anthropic requests are unchanged.

`SenseNova-Flash-Lite-20260727-v39-fp8-step4k-dpov2-mtp` rejects `none`, so its
default when thinking is disabled is `low`. This also applies to summaries and
other auxiliary requests through the same adapter; it does not enable session
thinking or make auxiliary calls inherit `high`. Explicit endpoint overrides
still take precedence: configuring `none` for this deployment will still be
rejected by its server. Other SenseNova models keep their existing defaults.

The CLI can update and inspect the same setting:

```bash
box-agent config --set reasoning_effort_when_disabled low
box-agent config --get llm.reasoning_effort_when_disabled
```

Remove the key or set it to `null` to restore the previous behavior. No automatic
parameter negotiation is performed. A deterministic HTTP 422 is returned as an
error without repeating the same invalid request, including in the streaming
path. Retryable transport/service failures retain their existing retry policy.

## Configuration ownership and process boundaries

| Client or process | Source of this option |
| --- | --- |
| CLI, API verification and ACP startup client | Main `config.yaml` root key. |
| A `.for_model()` clone | The original client's endpoint option; selecting a different model keeps the same endpoint. |
| A session bound to an immutable model profile | That profile's optional `reasoningEffortWhenDisabled` field. It does not inherit the fallback client's option. |
| Bundled web-extraction MCP server | Its own `Config.load()`. Managed MCP configuration forwards `BOX_AGENT_HOME` so the subprocess reads the intended profile directory. |
| Legacy `lite_llm` configuration block | Its own optional `reasoning_effort_when_disabled`, defaulting to `null` independently of the main endpoint. Current CLI/ACP utility routing uses the main client; adding a `lite_llm` block does not enable a separate utility client. |

For hosts that generate model-profile revisions, include the option in the
new revision for the affected endpoint, for example:

```json
{
  "profileId": "compatible-service",
  "profileRevision": "compatible-service-r2",
  "provider": "openai",
  "apiBase": "https://inference.example/v1",
  "defaultModel": "SenseNova-Flash-example",
  "reasoningEffortWhenDisabled": "low"
}
```

This is one profile entry in the existing registry, with credentials supplied
through the existing profile mechanism. The runtime supports this field; a host
that writes registry entries must include it explicitly. Do not mutate an old
immutable revision to change its meaning.

After changing configuration, recreate the Agent client and restart the MCP
subprocess. The web-extraction server caches its client; editing a file does not
change an already running process. If an MCP server uses another
`BOX_AGENT_HOME`, configure that profile separately.

## Verification boundary

The regression tests exercise both SDK request paths, parent-to-child inheritance
across turns, utilities, profile isolation, deterministic 422 handling, and a
real MCP stdio subprocess with an offline HTTP transport. These prove source
behavior and configuration propagation. They do not prove a deployed runtime was
rebuilt or restarted, endpoint behavior on a live service, or end-to-end PPT
delivery quality.
