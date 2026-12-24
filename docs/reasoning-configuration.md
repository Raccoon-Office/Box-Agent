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

ACP `initialize` advertises `_meta.raccoonThinking.protocolVersion: 1` for
session binding and `_meta.promptThinking.protocolVersion: 1` for per-turn
changes. Check capabilities for each runtime process. With older runtimes,
continue to rebind via `session/resume` when changing preferences.

`session/new`, `session/load`, `session/resume` and `session/prompt` accept
`_meta.llmBinding` together with one of `raccoonThinkingLevel` or
`reasoningEffort`. For example, on an already bound hosted session, send
`"_meta": {"raccoonThinkingLevel": "level_3"}` with the prompt. A prompt
can change just the preference, just the model, or both. An explicit choice
replaces the other field. Later prompts inherit the choice when omitted.
A smaller context window must pass the usual input preflight before the
model and preference switch together. A prompt with `historyEdit` reuses
the current session binding and ignores any model and effort selections
on that prompt. It does not restore the original turn's model.

For compatibility, `session/new`, `session/resume` and `session/load` accept
a saved `reasoningEffort` on a managed gateway model and a saved
`raccoonThinkingLevel` on a gateway entry with `managed=false`. The provider
keeps its existing behavior. The managed route omits native effort and
the unmanaged route omits the unified field. A native endpoint outside
the gateway still rejects `raccoonThinkingLevel`.

An explicit `session/prompt` override must match the target model. A known
managed model accepts `raccoonThinkingLevel`, and a native model (including a
gateway entry with `managed=false`) accepts `reasoningEffort`. A conflict returns
ACP error `-32602` before binding the turn, updating connector selections,
or changing the saved preference. The host can correct the request and
reuse the same turn ID. For clients that skip `session/new`, Box-Agent
validates the prompt's model and thinking options before creating a session
or its log. It reuses the validated default profile for that request.
A model-only switch still adapts the saved preference.

For a gateway model with a missing or malformed catalog entry, use
`raccoonThinkingLevel` on `session/prompt`. An explicit `reasoningEffort`
override returns `-32602` and preserves the previous choice because the
gateway filters native controls on this route. For compatibility,
`session/new`, `session/load` and `session/resume` still accept a saved
native effort on that route. Its presence does not enable native controls.

Keep the user's preference separate from the effective request. For example,
a saved `off` becomes `level_1` on a model requiring thinking, then returns to
`off` when switching back to a model that can disable it. Switching to a
native endpoint without a new preference uses its disabled/default policy.
An internal idle wake preserves whether the level was explicitly selected
for this model or inherited from another model. A host-initiated resume
continues to use the options provided by that host.
Changing only the thinking preference leaves idle recovery unchanged.
With `idleSessionResume: true`, a prompt after idle cleanup still returns
`SESSION_RESUME_REQUIRED` so the host can restore the session. For older
hosts, automatic wake uses the updated preference.
Updating only the context window, output limit, routing pool or profile
revision on the same hosted provider, endpoint and model preserves an
explicit level even when the catalog lacks that model.

When a resumed model has a smaller context budget, its explicit level
belongs to that target while the previous model prepares the history.
After idle cleanup or runtime replacement, Box-Agent reopens a saved
profile only if its provider and normalized endpoint still match. If the
previous route is unavailable, an ordinary prompt can restore directly
with its explicit target or, if omitted, the verified pending target.
The restored target handles ordinary context preflight and stays bound
if that preflight fails or is cancelled. Cancellation during lookup
preserves the snapshot. Without a usable target, the host can retry
with an updated binding.
A history edit uses the previously accepted model and thinking preference.
The next ordinary prompt still attempts the pending switch.
If a host input policy answers locally, the latest selection that needs
context preflight stays pending until the next ordinary model request.
An automatic continuation triggered by a late device result also counts
as an ordinary model request. Cancelling preflight preserves a previously
accepted pending choice, even if the runtime is replaced. A choice first
supplied on the cancelled prompt does not become pending.

The current and pending profiles each retain their accepted route.
A recovered revision on the same route is allowed. Changing only the
token budget does not select a new route. If the required route cannot
be verified, Box-Agent returns `-32602` before sending history or
accepting the turn. This includes history edits, which require the
previous route even when a pending target is available. The host can
rebind and retry the same turn ID.

While a switch is pending, automatic idle cleanup skips the session and
keeps its log writer open. The session becomes eligible for idle cleanup
again when the switch commits or the pending choice is cleared. Staging a
choice, cancelling or rejecting preflight, and reselecting the active binding
all preserve the existing idle recovery policy. With `idleSessionResume: true`,
the host must still restore a retired session before a prompt can run.
A committed change to the model binding makes Box-Agent responsible for
reopening it with the updated settings.
During a subsequent `session/resume` or `session/load` in the same
process, an explicit model takes priority. If omitted, the
pending model takes precedence over the default. The host can update the
thinking preference without bypassing context preflight. An immediate
switch clears any older pending selection, even on a local reply.
Changing only the budget on the first prompt preserves the level. Selecting
the previous model instead supersedes the pending switch. If a deferred
switch fails its budget check, subsequent prompts and idle wake use the
previous model and its previous thinking preference.
Once the switch commits, ordinary delegation and batch file synthesis use
the new thinking setting in the same turn.

While a prompt is waking a session or reading its profile, a concurrent `session/resume` or
`session/load` for the same session returns `SESSION_BUSY` (`-32010`),
including when the two requests use UUID and legacy `acp-v1-` handles.
The host can retry the restore after preparation settles. Both handle
formats retain the same pending model on a live session. A successful
restore invalidates the old handle's idle snapshot. A failed restore
leaves the snapshot available for retry.

For clients that skip `session/new`, the original prompt handle remains
reserved through implicit creation. The client can cancel using that handle
while the default profile loads. A concurrent prompt on the same handle
returns `SESSION_BUSY` until preparation settles. Other sessions remain available.

The desktop stores `models[].params.raccoon_thinking` as
`raccoonThinkingModels` in the authenticated profile. Box-Agent applies
valid catalog capabilities to explicit and inherited preferences alike.
For missing or malformed capabilities, only an explicit level on a hosted
OpenAI-compatible route can fall back to gateway validation. The main request
sends `raccoonThinkingLevel` (`off` or `level_1` through `level_5`) as the
top-level HTTP field `raccoon_thinking_level`. An inherited level, child model
or auxiliary call cannot activate that fallback, even when manual routing
reuses the main client. Profile credentials, endpoint
and context limits still apply. A valid but outdated capability remains in
effect until the host refreshes its profile.

Catalog metadata distinguishes managed supported, managed unsupported, and
unmanaged entries. `managed` may be omitted only on an otherwise valid managed
capability for backward compatibility. An explicit non-boolean is invalid.
Unmanaged entries require `supported=false`, `can_disable=false`, an empty
`display_levels`, and no `default_level`; they preserve the native request route
and do not emit a unified field. Hosts hide/disable unified controls without
claiming that upstream thinking has been disabled, and retain the saved preference.
Managed unsupported entries instead require `can_disable=true` and
`default_level=off`; their unified route sends `off` when thinking is off and no
level otherwise. A managed model with `supported=false` still accepts an
explicit preference such as `level_5`. Box-Agent saves it for the session
and omits the level from that model's main request. A later model-only
switch to a managed model that supports thinking applies the saved level.

Sparse display levels affect presentation only. A saved `level_4` still
sends `level_4` even when the UI displays the `level_5` label. The Raccoon
gateway is identified by a hosted profile with an attached capability catalog,
or by a configured gateway origin (`xiaohuanxiong.com` and its subdomains,
private deployment `RACCOON_PRIVATE_OFFICE_URL`, or local gateway origin). Without a matching
capability or explicit fallback, ordinary gateway requests leave thinking to
the backend. Native controls are filtered there.

The two ACP effort fields are mutually exclusive. Invalid values (including
null), conflicting fields, or a unified choice outside the gateway return
ACP `-32602 Invalid params`. Utility and summary requests retain the disabled
policy, including the minimum level on models that cannot disable thinking.
Native main-request Fast is evaluated by the provider adapter.

The business backend owns native model translation and must be deployed with
its matching LiteLLM support. Capability availability gates adoption; local tests
do not establish deployment or live-provider acceptance.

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
