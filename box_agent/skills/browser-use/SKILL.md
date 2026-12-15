---
name: browser-use
description: "Execute browser tasks after the shared Web Access Routing policy selects a channel. Covers independent managed browser automation and the user browser connector, page interaction, forms, screenshots, browser sessions, visible/background browsing, and recovery. Browser choice, page state, and visibility are separate; preserve the selected namespace and user-owned final actions."
keywords:
  - 浏览器
  - 网页
  - 网站
  - 页面
  - 标签页
  - 当前页
  - 打开网址
  - 打开链接
  - 系统浏览器
  - 默认浏览器
  - 真实浏览器
  - 可见浏览器
  - 有头浏览器
  - 带头浏览器
  - 无头浏览器
  - 登录态
  - Cookie
  - 内网
  - 网页抓取
  - 网页自动化
  - 公开检索
  - 批量抓取
  - 爬虫
  - 表单
  - 人工接管
  - 让我检查
  - 我最后提交
  - browser
  - current tab
  - headed
  - headless
  - playwright
  - chrome
  - scrape
  - crawl
---

# Browser Use

## Routing contract

Follow the shared **Web Access Routing** policy before selecting a tool. There are exactly two browser modes:

- Independent managed browser automation uses Playwright MCP.
- The user's visible real browser uses the connector and the user's existing page, login, extensions and network access.

For local HTML rendering, page screenshots, layout or interaction checks, use the managed browser unless the user specifies another browser. Browser checks do not require desktop control. If the selected browser is unavailable, report the browser issue without requesting desktop setup.

For authored interactive HTML, use one time source for rendering, seeking and controls. For temporary publication files, test motion early, batch related fixes, then commit the checked draft and verify the published copy. Keep a working copy before edits. After the last edit, reload the actual delivery entry with unchanged relative paths. Check for uncaught errors (pageerror) and failed resources, then exercise controls and verify that the scene changes with the displayed state. A successful test command with reported page errors still fails. Fix demonstrated defects only, then repeat the affected checks.

For your own local, offline animation with a range timeline, run the installed `scripts/check_motion.py` as your browser acceptance step. Use the final document in its delivery folder. If the exporter already reports measurements for this exact version, use them directly. Reading source or help text cannot establish playback.

```sh
"$BOX_AGENT_PYTHON" "<browser-use>/scripts/check_motion.py" final.html --target "#object" --slider "#time" --play "Play" --pause "Pause" --replay "Replay"
```

Skip this for static pages and unrelated tasks. Derive range, stage and chart expectations from the request or original data, never from the implementation. Run it with the managed Python, the final HTML path, `--target` and `--slider` CSS selectors, and `--play` with the accessible button name. Pass `--range MIN MAX` in the user's stated units when specified. Compare the largest frame displacement and any isolated speed spike in `localJump` against nearby positions, including the last frame. Use a continuous easing function across joins. A reported discontinuity needs review against the intended motion. For fast diagnosis, `--sweep` samples the native slider at up to 240 intervals. Use `spikes` to locate discontinuities, then rerun without `--sweep` to verify actual playback. For timed stages, use `--stage SELECTOR` on the current status text and repeat `--phase START LABEL` for each expected start and its identifying text in slider units. Match the specified timing during playback and after seeking. For pause and replay controls include `--pause NAME --replay NAME` for the same real playback. Read the returned `controls` and `issues`. Check resume separately. For SVG motion along a curve, use distance along the path (`getPointAtLength`) to keep joins continuous. On a null error compare the reported failed lookups with the current markup and event handlers.

For animated bars sharing a zero baseline, use `--bars "CSS selector" --values N N ...` in place of `--target`. Supply data in element order. Use `--vertical` for columns. For one exposed GSAP timeline the probe seeks near the end or to `--at SECONDS`, preferring the composition's `seekHyperframes` hook. A seek does not verify autoplay. For a self-playing page without a timeline, specify `--at SECONDS` to wait before sampling. For a shared percentage axis, add `--axis` with the selector of the full 0% to 100% span. When the bars have full 0% to 100% background tracks, pass their selector with `--tracks` in bar order. Confirm the track and bar origins align with zero. Compare the measured widths or heights with the data, then check the exported frame.

To check an exported movie in the same invocation, add `--video final.mp4 --contact new.png`, or pass the movie alone as input with `--contact new.png`. Add only requested constraints (`--size W H --duration SECONDS --fps FPS --codec NAME --silent`). Inspect the decoded frames, including the end state. Parameters alone cannot confirm the content.

After a failure, check the outcome in the selected channel. Switch only as permitted by Web Access Routing, respecting explicit choices, state dependencies and access restrictions. Start with fresh tabs and refs in the new channel.
Stop before the final action whenever the user owns it, in either namespace. Review or personal submission alone does not select the user's browser. Sending, purchasing, publishing, deleting and submitting retain their confirmation requirements.
The parent may explicitly delegate available `managed_browser_*` tools to a
sub-agent. Each child owns a separate managed browser context, including cleanup
on cancellation; its pages are not the parent's pages. Tools are not added to a
child by default. A shared-context managed tool cannot be delegated; keep that
work in the parent. User-browser tools, native CUA and both REPL interfaces stay
with the parent. Do not bypass those limits through shell or code tools.

## Browser REPL

Look for the current description of `browser_repl_js` in the conversation.
If it contains a `tool_ref`, call **`call_tool`** with that exact reference now.
The descriptor's `name` identifies the target. The model's function call is
named `call_tool`. If the reference is missing or expired, use `tool_search`
with `{"tool_names":["browser_repl_js"]}`, wait for its result and use the
returned reference on the next model step. Reuse a current reference across
cells. On a legacy interface that offers names directly and has no call_tool,
use only the name actually offered in that model step. Apply the same rule to `browser_repl_reset` if a reset is needed.

For example, replace the placeholder with the returned reference.
The outer object has two fields. All Browser inputs, including an optional
`title`, belong inside the serialized JSON string.

```json
{"tool_ref":"<returned tool_ref>","arguments_json":"{\"mode\":\"managed\",\"code\":\"var browser = await cua.getBrowser('managed'); var tab;\",\"title\":\"Connect to the managed browser\"}"}
```

Use the mode selected by Web Access Routing on every call. If the host reports
that the Browser REPL requires repair, report the reason and continue any
independent authorized work. If no REPL is offered after discovery, search the
selected backend with `tool_search({"server_name":"browser-gateway"})` for user
mode or `tool_search({"server_name":"playwright"})` for managed mode. These are
MCP server names, not connector IDs: do not put them in `connector`. Use the
returned schema and tool_ref through call_tool. An empty keyword search alone
does not establish that a browser is unavailable. Distinguish missing tools,
disabled servers, disconnected or paused extensions, permission denials and
page-load errors. A missing REPL can use the same browser's legacy entrypoint;
a denial or connection failure is not permission to switch browsers, native
desktop control, or shell automation. If neither entrypoint is available,
report the selected browser's issue and continue independent authorized work.
REPL adoption is incremental: the selected backend's existing tools remain
available for capabilities absent from the REPL. Before starting such work,
discover the exact tool and follow its schema. This includes
`browser_read_section` for chunked articles, `browser_connector_submit` with
explicit confirmation, and managed full-page screenshots, network inspection,
dragging or `managed_browser_run_code`. Keep the same browser mode and session.
Take fresh observations and refs when changing interfaces; REPL refs cannot be
passed to legacy tools. After an uncertain action, observe its result first;
changing interfaces does not make replay safe.

### Work on a single page

In a fresh REPL, run the initialization shown above once. For user mode, use
`user` in both the mode field and `getBrowser`. Read the returned manual, then choose one entry:

- Open a requested URL in a new managed tab: `tab = await browser.newTab("https://example.com/");`
  (substitute the requested URL).
- When asked to open a URL in the user browser: `await browser.openAndRead(url);`
- Work on the current page in either mode: `tab = await browser.getTab("current");`

Binding displays a snapshot or, for a named managed tab with a pending modal,
its modal notice. If it reports only the modal, handle the observed dialog on
that tab according to the user's intent, then read a fresh snapshot. To navigate
a bound managed tab to a known URL, run
`await tab.goto(url); await tab.getState();`. Reserve `newTab` for a new page.
For a field, use `await tab.fill(ref, text)` directly. A click consumes its ref,
including inside the same cell. Use a new snapshot before any subsequent ref action.

**Keep the tab, refresh the ref.** Reuse `browser` and `tab` separately in each
mode. Keep an already initialized alias when resuming an older session.
With a compatible browser backend, `DOM: diff` lists changed lines and
`DOM: unchanged` confirms a refresh. A ref for an unchanged control can remain
usable in the same document after the refresh. Use `await tab.getState({disableDiffing: true})`
to locate a target absent from an inline diff. Navigation to a new document, including
reload, expires its earlier refs. Older hosts or Chrome extensions issue new
refs per snapshot. After a failed cell inspect the effects already applied, then
continue only the unfinished steps. Keep temporary declarations inside an awaited
async function.

If the tool shows a head/tail preview and the target is missing, use an
awaited async function to read `await tab.getState({emit: false})` and print
only the matching controls and refs. Filter `state.dom.text` by line for managed or
`JSON.parse(state.dom.text).data.elements` by name or role for user Chrome.
Use the confirmed ref in the next cell.

### Navigate and read in the user's browser

When the user asks to open a URL, `await browser.openAndRead(url);` opens a new active Chrome tab and returns the Gateway extraction from that tab in one call. Use its URL, title and content directly. On `url_mismatch`, report the redirect and ask before reading the active page or opening another tab.

For a request such as “open the event page in my Chrome and click Registration details”, `openAndRead` returns content without assigning `tab`. If the interaction is authorized, run only `tab = await browser.getTab('current');` in the next cell. Compare the snapshot URL and title with the intended page. If they match, click with the link’s fresh ref in the following cell; otherwise stop and ask. For a read-only request, the extraction suffices.

A URL given as the expected current page is a check on page identity. For that request, compare the URL and title in the binding snapshot with the requested page before calling `await tab.readText();`. If they differ, skip the body read and ask whether to open the requested URL in a new tab. Verify the returned URL and title again before using the body. Report outline-only or partial coverage.

For an outline/chunked result, retain its `session_id` and use
`browser_read_section` for the returned section IDs in that same session.
The first user-browser read can observe the active tab. Later current-page
operations stay bound to that tab, even after a focus change. If the tab
differs or cannot be verified, skip the affected operation and keep the target.
On `tab_mismatch`, ask the user to return to the original tab if available.
Do not retry against another active page or replay input automatically.
When the user requests opening a new URL, use the URL workflow above and
acquire a fresh Tab and refs for any subsequent interaction.

### Managed multi-tab workflow

Opening or closing a tab expires previous managed IDs. An independent redirect
can also expire an ID while the tab count stays the same. On `StaleTab` or
`HandleScopeMismatch`, use the managed manual's list-and-rebind example:
inspect the latest URL, title and active status in `browser.listTabs()`, then assign
`tab = await browser.getTab(id)` using its fresh ID. Inspect ambiguous matches.
If named binding returns `AmbiguousTab` because several tabs share a URL, use
the compatible `managed_browser_tabs` inventory and its current index with the
managed tools. Do not guess or replay an action through the rejected handle.

A managed `evaluate()` invalidates all element refs, including a read-only
evaluation. For example, run these in order:

```js
await tab.evaluate('() => document.title');
await tab.getState();
```

In the next cell, click with the complete ref for the intended control.
For page code containing newline escapes or regex backslashes, use a
`String.raw` template as in the managed manual's price example.

Managed actions also include `tab.scroll({deltaY: 450})`,
`tab.pressKey('super+a')` (Command+A on Mac), `tab.hover(ref)`, and
`tab.evaluate('() => document.title')`. Use `tab.back()` for history,
`tab.waitForText(text)` for a page condition, and `tab.selectOption(ref, value)`
for a native dropdown. Managed clicks accept options such as
`await tab.click(ref, {button: 'right'})`. In user mode call `await tab.click(ref)`
without options. Both modes require an observed element ref for click and fill.
The managed manual shows how to handle an observed dialog on the same tab.
On `DialogTabRequired`, bind the original page by its listed ID and check the
pending dialog before answering it. For keys pass exactly one string, e.g.
`await tab.pressKey('shift+Left')`. A second argument such as
`tab.pressKey('a', {modifiers: 4})` or an unknown key raises `InvalidArguments`
before sending that key. Earlier actions in the same cell may have completed.
Tab rejects fn, F1–F12, Caps Lock and standalone modifiers. This keyboard interface
is available only in managed mode.

| Browser result | Recovery |
| --- | --- |
| `StaleObservation` | In a new cell run only `await tab.getState()` on the intended page. If an inline diff omits the target, request a full snapshot with `await tab.getState({disableDiffing: true})`. Use the confirmed target's ref in the next cell. |
| File chooser already open | Use `tab.uploadFile(null, path)` on the same tab. Snapshots or a second click may fail while the chooser is open. To open it from the page, use `tab.uploadFile(ref, path)` with the latest ref of its control. Use an existing, user-selected file in the session workspace. |
| Target outside a nonzero viewport | Confirm the intended page, scroll the target into view, then get a new ref before clicking. |
| `BROWSER_VIEW_EMPTY` or a more specific empty-capture code | Bring the intended task and its managed view into view. Check the viewport dimensions. For a zero viewport, restore the panel and retry once after layout recovers. With positive dimensions, keep the layout and report the capture error alongside the snapshot evidence. |

Write top-level `await` statements without a top-level `return`. If using an
async IIFE, await the IIFE itself.
User mode has no screenshots, tab management, or managed-only actions above.
CUA App methods are unavailable here. Native App tasks use `computer-use` and
`cua_repl_js`. Await all operations; after timeout/cancellation reobserve rather
than replaying the code. Reset leaves user tabs open.

## Switch the managed browser window

Background operations default to headless unless the host provides an integrated visible page. When the host can display the current page, use its presentation control and preserve the session. Continue the existing session mode for follow-up steps.

Use the discovered `mcp_config` tool with the following target inputs via the current tool interface.

1. Call `mcp_config(action="inspect_browser")`. Prefer `source=runtime`; a config-file result does not prove a running browser exists.
2. Use `mcp_config(action="set_browser_mode", mode="headed")` or `mode="headless"` to request the launch mode. This verifies startup for the current session. It does not modify global configuration or restart other sessions. In the desktop client the host controls panel visibility in either mode.
3. A restart can lose open tabs, unsaved forms and element refs. Keep the current session when the user's unsaved work must be preserved.
4. After `state_reset=true`, reopen the intended URL, bind the tab again and take a fresh snapshot. The embedded host can retain cookies in its profile. Verify the page's login state before reporting it.
5. If switching is unsupported or fails, report that a visible window has not been verified. Do not patch global MCP arguments, create duplicate config entries, or silently use the user's real browser.
6. Confirm that the host or the user can see the intended page before reporting it as visible. If the page was accessed in the background, say “已在后台访问页面”. Do not suggest enabling Playwright when runtime tools are already working.

## Recover from headless-only failures

Use headed recovery when the current managed MCP is headless and there is concrete evidence that the browser environment is blocking progress, such as a human-verification challenge that cannot be completed or displayed, a persistent anti-bot/interstitial loop, or behavior that works only in a full visible browser. Do not use headed mode as a generic first retry for timeouts, bad selectors, network errors, or application bugs.

If the verification page is visible, leave it open and wait for the user. If headless and the current page cannot be shown, use the switch procedure above once; after a reset reopen only the original navigation URL. Never replay the click, form submission or purchase that led to the challenge. After the user confirms completion, take a fresh snapshot in the same browser and verify the page before continuing. Do not solve, outsource, or circumvent the verification.

Window mode is session-local and lasts until the session/runtime closes. Host configuration remains the default for new sessions. The managed browser uses its own profile, separate from the user's Chrome login.

Describe the two modes to users as the independent browser and their currently logged-in browser.
