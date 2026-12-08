---
name: recommend-connectors
description: When a task requires an external app, service, authorization, or third-party data that available tools cannot provide, recommend relevant connectors. Also use when the user asks to show a missed connector card again.
metadata:
  version: 0.1.0
---

# Recommend Connectors

Use this Skill when the current task needs an external capability that available tools cannot provide, or the user asks to show a missed connector card again.

## Workflow

1. Load `search_connectors` and `suggest_connectors` with `tool_search` using `tool_names`. Invoke them through `call_tool` with the returned `tool_ref` and schema-valid `arguments_json`; reuse valid definitions. Search with `queries`: one to three capability terms or platform names, preserving sources explicitly requested by the user.
2. Keep only candidates that directly help the task. Candidates with `action: null` are ready: use their business tools or related CLI Skill without a setup card. Already-bound connectors can be recommended when their returned `action` requires setup.
3. Select at most three alternatives for the same task step. Every ID must exactly match an `id` returned by this search. The user selects one; handle independently required services in separate task steps.
4. Call `suggest_connectors` once with the latest `search_id` and all selected `connector_ids` to submit one card. Target arguments (replace placeholders with returned values):

```json
{
  "search_id": "<latest search_id>",
  "connector_ids": ["<candidate id 1>", "<candidate id 2>"]
}
```

## Rules

- Submit at most one successful card per turn. Do not submit cards in parallel or batch a card with actions that depend on the user's choice. Successful submission ends the turn; the client displays the card. Do not wait or poll for the countdown.
- Let the user initiate setup from the card. Submission does not mean the connector is connected or authorized.
- Do not replace the card with a text list.
- If no relevant candidates are found, continue the original task without describing the internal search process.
- After a skip, timeout, or cancellation, do not repeat the same candidates in the automatic continuation. If the user later asks to show the card again, search afresh and use the new `search_id`; use ready capabilities directly.
- `search_connectors` is the only source of candidates. Never invent IDs or use web search to find connectors.
