---
name: recommend-connectors
description: Find and recommend connectors (MCP) first for a named service or tasks involving records or actions in an external system. Use a matching selected, ready connector directly. Also use for connection, enablement, reauthorization, retry, selection, or showing a missed card again.
metadata:
  version: 0.1.0
---

# Recommend Connectors

Honor the user's choice of source. When a selected connector covers the request, discover and invoke its business tool or use its associated CLI Skill, even if the user did not repeat the service name. Otherwise, for a named service or a task involving an external system's records or actions, search the directory before using general-purpose tools. If setup is needed, offer the matching connector.

## Workflow

1. Load `search_connectors` and `suggest_connectors` with `tool_search` using `tool_names`. Invoke them through `call_tool` with the returned `tool_ref` and schema-valid `arguments_json`; reuse valid definitions. Search with `queries`: one to three capability terms or platform names, preserving sources explicitly requested by the user.
2. Keep only candidates that directly help the task. Candidates with `action: null` are ready: use their business tools or related CLI Skill without a setup card. Previously authorized connectors use the same card flow when their returned `action` requires setup or recovery. Follow that action; permission denial, network errors, or missing tools alone do not imply that reauthorization is needed.
3. Select at most three alternatives for the same task step. Every ID must exactly match an `id` returned by this search. The user selects one; handle independently required services in separate task steps.
4. Call `suggest_connectors` once with the latest `search_id` and all selected `connector_ids` to submit one card. Target arguments (replace placeholders with returned values):

```json
{
  "search_id": "<latest search_id>",
  "connector_ids": ["<candidate id 1>", "<candidate id 2>"]
}
```

## Rules

- Successful submission ends the turn; the client displays the card. Do not wait or poll for the countdown.
- Let the user initiate setup from the card. Submission does not mean the connector is connected or authorized.
- Do not replace the card with a text list.
- If no relevant candidates are found, continue with another source only if it meets the user's requirements. If a required source is unavailable, explain which part needs access.
- After a skip, timeout, or cancellation, do not repeat the same candidates in the automatic continuation. If the user later asks to show the card again, search afresh and use the new `search_id`; use ready capabilities directly.
- `search_connectors` is the only source of candidates. Never invent IDs or use web search to find connectors.
