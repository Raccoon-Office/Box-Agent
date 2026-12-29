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

ACP initialize advertises `_meta.raccoon_thinking.protocol_version: 1`.
Hosts must verify this capability before sending an explicit unified preference;
older runtimes may silently ignore unknown metadata. The desktop rejects such
requests with upgrade/reset guidance, while omitted preferences remain compatible.
The capability must be renegotiated for each runtime process.

ACP carries the original preference, not the main model's derived HTTP value.
For example, `off` on a required-thinking parent becomes `level_1` only in that
parent's HTTP request; a child using a disable-capable model still sends `off`.
Unsupported parent models likewise retain an enabled preference for later child
models and rebinding. Utility calls do not inherit it; they send explicit `off`.

Ordinary hosted business models use `_meta.raccoon_thinking_level`: `off`,
`level_1` … `level_5`. Whenever a request does not think (deep think off, no
preference, utility and summary calls), a cataloged model receives explicit
`off` (`level_1` when `can_disable=false`); the gateway's old-client default is
not relied on. The desktop reads `models[].params.raccoon_thinking` from
the ordinary model catalog and freezes the validated per-model capability map
as `raccoonThinkingModels` in its authenticated model-profile revision. Box-Agent
uses that profile metadata, never a model-name heuristic or a bare ACP flag, to
select the unified protocol. The OpenAI SDK extension emits the new field at the
HTTP top level, with no native reasoning controls. Model IDs are unchanged.

Catalog metadata distinguishes managed supported, managed unsupported, and
unmanaged entries. `managed` may be omitted only on an otherwise valid managed
capability for backward compatibility. An explicit non-boolean is invalid.
Unmanaged entries require `supported=false`, `can_disable=false`, an empty
`display_levels`, and no `default_level`; they preserve the native request route
and do not emit a unified field. Hosts hide/disable unified controls without
claiming that upstream thinking has been disabled, and retain the saved preference.
Managed unsupported entries instead require `can_disable=true` and
`default_level=off`; their unified route sends `off` when thinking is off and no
level otherwise.

Unsupported models send only `off`. `off` on a model that cannot disable
thinking becomes `level_1` for that request; the host preserves the saved `off`
preference. Sparse display levels round upward for presentation only: a saved
`level_4` still sends `level_4` even when the UI displays the `level_5` label.
Cloud Desktop validates the level against its own catalog. For a builtin
Raccoon chat gateway binding in `BOX_AGENT_RUNTIME_LOCATION=cloud` without a
local catalog, `session/new` or `session/resume` can supply `raccoonThinkingLevel`.
The main chat request forwards that level for the selected model or its automatic
candidates. Subsequent prompts only need the routed `llmBinding`. Automatic idle
recovery preserves the original model scope. This requires a runtime with
catalog-free cloud support; older runtimes may advertise protocol v1 and still
reject the level. Without a local catalog, auxiliary requests omit the unified
level and retain the endpoint's existing policy.

Otherwise missing/malformed capabilities disable the control. Off the Raccoon gateway
they retain the old native route. On the gateway (an api_base host of
`xiaohuanxiong.com` or any subdomain, or a hosted profile that attached
`raccoonThinkingModels`) the request carries no thinking control at all: the
gateway filters native fields for ordinary models and applies "off if possible,
otherwise the lowest level". Sending `thinking.type`, `reasoning_effort` or
`enable_thinking` there was silently dropped, so turning thinking off did not
reliably turn it off. Special catalogs (explicit unmanaged entries) and custom
native profiles off the gateway retain their native behavior.

The new and legacy ACP effort fields are mutually exclusive. Invalid values
(including null), conflicting fields, or a new field without a hosted capability
outside the cloud case above return ACP `-32602 Invalid params` before workspace
creation. With a catalog, utility sessions and in-session summaries send `off`
instead of inherited unified levels. Native utilities retain the endpoint's
existing disabled policy. Explicit main-request Fast is evaluated
by the provider adapter; `thinking_enabled=False` always means the auxiliary/
legacy disabled policy, without a session-effort override.

The business backend owns native model translation and must be deployed with
its matching LiteLLM support. Capability availability gates adoption; local tests
do not establish deployment or live-provider acceptance.

## Native host selection

ACP `session/new` and `session/load` accept optional `_meta.reasoning_effort`:
`fast`, `low`, `medium`, `high`, `xhigh`, or `max`. Invalid values fail validation.
When present, this field takes precedence over `deep_think`; omission keeps the
legacy boolean behavior. It is independent of the three-level `execution_profile`.
Hosts must recreate/load the ACP session to change effort between turns.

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
