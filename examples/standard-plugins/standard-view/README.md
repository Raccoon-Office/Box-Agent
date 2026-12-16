# standard-view@1.2.0

A neutral, offline MCP App with a **Standard View** composer toggle and a **Standard View Panel** sidebar entry. The server needs Python 3 available as `python` on the selected target; it imports only the standard library and needs no credentials.

| Entry | Name | Input / output |
| --- | --- | --- |
| Package, Skill and stdio server | `standard-view` | No dependencies beyond Python 3 on the selected target |
| Initial tool (model) | `show_text` | `{"text":"A"}` → `structuredContent: {"text":"A","invocationCount":1}` in a fresh process |
| UI resource | `ui://standard-view/view.html` | `text/html;profile=mcp-app` |
| Interaction (App only) | `wait_for_text` | `{"text":"A","seconds":5}` → echoes `A` after the wait, unless cancelled |

`invocationCount` counts successful `show_text` calls in **one server process**. It starts at one, may be shared by sessions using that process and resets on restart. A card displays its own saved result, not the latest call. Resource reads, reopening a snapshot and waits do not increment the count.

## Sidebar and display contract

`plugin.json` declares both entries in `extensions["com.raccoon"].slots`. Inspection and the active server's `_mcp/status` `standardPackage.slots` expose this ordered list:

```json
[
  {"type":"composer_toggle","skill":"standard-view","title":"Standard View"},
  {"type":"aux_pane","tool":"show_text","title":"Standard View Panel"}
]
```

- `aux_pane.tool` is the case-sensitive **remote** MCP name (`[A-Za-z0-9_][A-Za-z0-9._+-]{0,127}`), not `mcp__server__tool`. `__proto__`, `constructor` and `prototype` are reserved. No duplicate targets within a slot type. At most 32 slots; titles must be nonblank, free of control characters and at most 256 characters. Optional package-relative `icon` files are checked but not projected. Slots do not run commands or grant access.
- Independently, `show_text` advertises `_meta.ui.preferredDisplayMode: "panel"` on its MCP **tool descriptor**. For standard package UI tools, both the ACP `tool_call_update._meta.mcpApp` marker (live and history) and `_mcp/apps/snapshot` result record the matching entry (`auxPane: true`) and the descriptor's `preferredDisplayMode: "panel"` independently. `standardPlugin` remains `{id, version, server, tool}`. A preference alone creates no entry. Without a preference, the host may still offer the verified entry.
- The hint is optional. The host can open the selected result in a panel using the App's `fullscreen` mode or keep it `inline`. Use the original target, authorized `sessionId` and `toolCallId` for snapshot and resource reads. Neither a history marker nor the sidebar entry authorizes a new call or a lookup by latest result.

## Try it

1. In an authorized MCP Apps session with this package enabled, select **Standard View** in the composer. Enter **Show `A <b>literal</b>` and keep the turn active while I test the card**, then press Send. Box calls `mcp__standard-view__show_text`. Open the result; the angle brackets should appear as text. Note the invocation number.
2. Click **Wait 5 seconds**. The card should show `Wait returned: A <b>literal</b>`. Start another wait and click **Cancel wait** before it completes. The card reports **Cancellation requested.** That is a local request, not proof of the server outcome: check the host's call and cancel receipts for the same interaction in the original session.
3. Ask for a new card with `B`. On a supporting host, use **Standard View Panel** to open A, close it, open B, then reopen A. Expect the original text each time and counts `1, 2, 1` on a fresh server. Another session must not be able to read A. Back in the original session, explicitly request `C`: expect `3` with no other caller or restart.

From the Box-Agent root in an existing development environment, check the package and exercise real stdio without installing it into a profile:

```sh
python -m box_agent.acp.server --inspect-standard-plugin examples/standard-plugins/standard-view
python -m pytest -q tests/test_standard_view_fixture.py
```

The source tests exercise real ACP and MCP stdio with local and cloud-shaped file projections, history reload, cross-session rejection, resource reads and independent in-flight cancellation. They do not verify deployed desktop or cloud UI, routing or account authorization.
