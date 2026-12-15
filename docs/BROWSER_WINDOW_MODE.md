# Managed browser window modes

When a session registers `browser_repl_js`, models select `managed` (Playwright
MCP) or `user` (the connected browser) through its `mode`. Both backends are
available alongside existing browser MCP tools. Previously authorized browser
tool references remain valid. The REPL is an additional interface; unmapped
capabilities such as chunked reads, confirmed submission, full-page screenshots
and network inspection use the selected backend's existing tools. Reobserve
before changing interfaces after an error; never replay uncertain input.
A parent agent can discover and call the browser MCP tools its host already
enabled and authorized, including without a Browser REPL. This includes ordinary CLI
sessions and Windows and Linux hosts. A macOS ACP host that selects the trusted
REPL can set `BOX_AGENT_REQUIRE_CONFIGURED_BROWSER_REPL=1` to require repair
if Node or the required worker sandbox is unavailable. A browser action error
does not change the session's entrypoint.

The main model selects the browser from the latest user request, the shared
Web Access Routing policy and the task's existing target. Tool visibility is
not a natural-language classifier: ordinary questions, negated requests and
quoted examples do not call for reading an active tab. The browser-use Skill
covers execution after that choice; no separate intent model is called.

When no Browser REPL is available, discover the selected backend with
`tool_search({"server_name":"browser-gateway"})` for the user browser, or
`tool_search({"server_name":"playwright"})` for the managed browser. These are
server names, not connector IDs. An empty keyword search does not establish
unavailability. Do not bypass connection failures or denials through a different
browser, native desktop control or shell automation.

The first current-page operation may observe the active user-browser tab.
Both browser interfaces then require the session's connector-attested tab,
regardless of follow-up wording. The model cannot replace it by selecting
the active page. A different active tab fails only the affected operation
and leaves the binding intact. The user can return to the original tab. An explicit
URL can still open a new target. A successful page operation without a tab
identity leaves the target unknown, so later current-page requests fail
without reading whichever tab happens to be active.

The session keeps the user-browser target in memory. The first operation
in each turn uses that state directly, even after context compaction. The
native store updates it as tool results are recorded and rebuilds it while
opening the session or applying a history revision. Clearing history clears
the target. There is no separate state file or per-turn history lookup.

Only a connector receipt supplies a tab identity. For older nested calls, the
dispatched action distinguishes a cached section from a live read even if
the result was moved to a file. A section can supply a fallback only when no
live operation has been recorded. A completed page operation without an
identity leaves the target unknown. Failed calls and managed-browser work
leave the target unchanged.

If the process stops after dispatching a live user-page operation or a user-mode
REPL cell and no result was recorded, recovery marks the target unknown.
This also applies to operations routed through `call_tool`. Undispatched calls
and cached section reads preserve the previous target.

Cancelled REPL calls retain receipts for completed page operations through the
normal tool-result history, including when worker cleanup outlasts the cancellation
grace period. The call remains cancelled; late cleanup cannot change its saved
receipt or authorize replaying an unfinished action.
This scope is installed by the public runtime composition boundary,
including direct Agent.run_events() without the REPL plugin. A successful URL
open invalidates the session's existing user Tab handles and refs, even when
direct tools open multiple URLs before the REPL runs again. Acquire a new Tab
before reading or acting on it.
This requires the matching Gateway, Electron daemon and extension protocol:
the daemon creates an opaque connection/tab binding, and the extension checks
the active Chrome tab ID before scripting. Extension reconnection invalidates
old bindings. Page metadata cannot supply that identity. Long-read results keep
their Gateway `session_id` for `browser_read_section`. A cached section may
identify its source tab but cannot replace a different session target or
restore a missing identity after a page operation. URL-based
reads/open operations do not require a previous-page binding. `session_call`
declares and receives `expected_tab` inside `args`, alongside its read parameters.
Connection loss or replacement after dispatch reports `connector_interrupted`
with outcome unknown; observe before continuing and do not replay input.

Available managed browser tools can be explicitly delegated to child agents.
Each child owns its context and closes only that context on completion or
cancellation. A shared-context MCP tool is rejected for delegation before any
browser work; the parent can still use it. User-browser tools, native CUA and both mutable REPL interfaces
remain parent-only. No browser tools are delegated by default.

In managed mode, `getTab('current')` follows the active Playwright page.
For work that must stay on one page, bind its ID from `listTabs()` instead.
The paired desktop MCP adapter attaches a host-owned context and Page identity
to each managed tab. Fixed REPL handles carry that identity through selection
and every read/input call. The adapter checks the actual captured Playwright Tab
before dispatch. Closing a page and opening the same URL in its old slot cannot
reuse the binding; navigation within the same Page keeps it. Page text cannot
create a receipt. Other MCP backends that expose only indexes and URLs cannot
support fixed REPL handles or `newTab`; they fail before input with
`StableTabIdentityUnavailable`. Existing managed MCP tools and the explicitly
floating `getTab('current')` remain available on those backends.

Browser REPL requires macOS and `plugins.repl.trusted_local_code: true`.
Both browser modes work in standard, unrestricted-filesystem and full-access ACP
sessions. Standard and unrestricted-filesystem sessions confine the Node worker
with the macOS sandbox. Browser actions still go through the selected backend. New configurations can omit the retired `plugins.repl.enabled`
key. When migrating a profile that explicitly set it to false, set
`trusted_local_code: false` to preserve its opt-out before removing the key.
Restricted macOS CLI sessions also prepare a sandboxed REPL when trusted local
code is enabled. Without a usable native REPL, macOS CLI, ACP and Python SDK keep fixed native
desktop tools backed by a session-owned adapter; this does not enable local
JavaScript. Fixed tools support older host Drivers after checking availability
and OS permissions. A selected REPL still requires its matching pinned Driver
and does not fall back after an identity mismatch. Disabling CUA or MCP disables
the fixed tools as well. `plugins.cua.tool_interface: driver` preserves the raw
Driver MCP interface, including on non-macOS platforms, instead of the App REPL
or fixed App tools. `ensure_cua_ready` remains available without a native REPL
to prepare the selected interface. Native desktop tools remain parent-only.

Deploy the matching desktop client, extension and bundled MCP adapter before
Box-Agent. Older connectors support the first current-page request but cannot
attest subsequent bound reads; stock managed MCP cannot attest fixed handles.
Source tests and component builds alone do not verify an installed host or GUI.

`mcp_config(action="inspect_browser")` reports the connected runtime's current
session mode before consulting the user MCP config file. A runtime response uses
`source=runtime`, `scope=session`, `mode=headed|headless`, `switch_supported`, and
`browser_started`. A config-file response is only a launch configuration, not
proof of a live browser. Shared or externally owned connections report mode
unknown and do not support session switching.

Use `mcp_config(action="set_browser_mode", mode="headed")` or `mode="headless"`
to request a launch mode. The embedded host controls panel visibility in either mode. This requires the
existing owned, isolated Playwright pool. The operation waits for the session's
in-flight tool call, closes its old context, and verifies a page in the requested
mode. Other sessions and the default MCP configuration remain unchanged.

The pool continues sharing the default browser process. A session selecting the
alternate mode owns an additional managed MCP process; the existing pool limit,
idle reaper, session close and runtime shutdown clean it up. No duplicate server
entries or host-wide reconnects are used.

The result reports `changed` and `state_reset`. Unsaved form edits can be lost.
After reset, reopen the intended URL, bind the tab again and obtain a fresh snapshot.
An embedded profile can retain cookies, so check login on the page. Re-selecting an
already active mode preserves the context. Failed or cancelled startup is not a
successful switch and its client is closed. Session mode is ephemeral and ends
when the session or runtime closes.

OfficeV3 keeps `--headless --isolated` as the new-session default. Its system MCP
file and user-editable MCP file remain separate. To show an existing embedded page,
use the host's presentation control and confirm that the page is visible. Existing
user tabs and login state still require Browser Connector; a headed managed
window does not inherit them.

## Recovering a managed browser

Before dispatch, Box-Agent checks a reused Playwright session. If the server has
discarded it, Box-Agent creates a fresh session once. If its managed server
process has exited, the next call starts a replacement shared by isolated
sessions, including when the process exits during the connection check.
A five-second probe timeout alone keeps the session intact and reports that
the action was not dispatched. A fresh session does not restore page contents
or element references. Open the intended URL and inspect the page before
using page-specific actions.

The desktop adapter can report `raccoonNavigationNotStarted` when the previous
page closed before binding. Only that explicit rejection allows one more
attempt to open the requested URL, provided the request was not bound to a
specific page. An interrupted click, submission or navigation with an unknown
outcome is never replayed automatically.

## Embedded host ownership

A host can supply an opaque, revocable capability in
`session/prompt._meta.browser_host_binding`. ACP scopes it to the current turn
and its child tasks. Immediately before calling the `playwright` MCP server,
Box-Agent adds it as `arguments._meta.box_agent_browser_binding`, including
the tab-close calls used by an explicit `browser_close`. It is not added to
model-visible tool schemas, recorded arguments, or session state. Other MCP
servers and hosts that omit the capability retain their existing behavior.

Raccoon Lab's embedded adapter validates that capability with its native host
before executing a tool. The host binds the browser context to the owning task
and reveals its first page before navigation can wait for certificate approval.
Ended or replaced turns cannot start another browser action with the old token.
The host must keep tokens out of renderer/debug events and revoke them on turn
completion, cancellation, or owner removal. Already-started operations retain
the existing cancellation semantics.

Per-session MCP pooling remains required: external `--config` files still
disable multiplexing because they can change browser ownership. The embedded
adapter loads its bundled viewport-only default internally. Each task and child
Agent owns separate pages; the Lab host intentionally shares browser login
storage within the same client account. This differs from standalone Chromium
contexts and does not provide access to the system browser's login state.

Deploy both the matching Agent runtime and host adapter to enable early
binding. Older runtimes use the final-result receipt path, so a first navigation
waiting on certificate approval may remain hidden until the call completes.

Verification: run `uv run pytest tests/test_playwright_session_pool.py
tests/test_mcp_playwright_multiplex.py tests/test_mcp_config_tool.py
tests/test_browser_use_builtin_skill.py`. A packaged host additionally needs a
rebuilt and installed runtime, restart, and a fresh live browser task.
