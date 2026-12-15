---
name: recommend-connectors
description: Discover and recommend connectors (MCP) for a named service or external business task when a matching connector is unavailable. Guide setup, recovery, and redisplay of a missed card.
metadata:
  version: 0.1.0
  user_visible: false
  allow_override: false
---

# Recommend Connectors

Preserve the user's requested source. Use connected capabilities directly. For a missing or unready connector, search the directory before offering a substitute.

For “从知识库读取”, use the built-in library or supplied files. If nothing is found, ask for the file or library location instead of searching connectors. “查乐享知识库” explicitly requests an external source.

## Workflow

1. Load `search_connectors` and `suggest_connectors` with `tool_search` using `tool_names`. Invoke them through `call_tool` with the returned `tool_ref` and schema-valid `arguments_json`; reuse valid definitions. Search with `queries`: one to three capability terms or platform names, preserving sources explicitly requested by the user.
2. Keep only candidates that directly help the task. Candidates with `action: null` are ready: use their business tools or related CLI Skill without a setup card. Previously authorized connectors use the same card flow when their returned `action` requires setup or recovery. Follow that action; permission denial, network errors, or missing tools alone do not imply that reauthorization is needed.
3. Select up to three relevant connectors for the same task step. Every ID must exactly match an `id` returned by this search. The user can connect or select one or more candidates on the same card. On continuation, use the ready selections that match the original request. Do not repeat unselected candidates.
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
- For an uninstalled cloud connector with `action: connect`, use the same card. The client downloads the package after the user accepts.
- Do not replace the card with a text list.
- If no relevant candidates are found, continue with another source only if it meets the user's requirements. If a required source is unavailable, explain which part needs access.
- After a skip, timeout, or cancellation, do not repeat the same candidates in the automatic continuation. If the user later asks to show the card again, search afresh and use the new `search_id`; use ready capabilities directly.
- On the first skip or timeout with no selection, briefly say you'll suggest fewer connectors in this chat and how to resume. Continue the task without asking for confirmation.
- `search_connectors` is the only source of candidates. Never invent IDs or use web search to find connectors.
