"""Capability-specific manuals; the upstream harness manual is not exposed."""
from pathlib import Path


def manual(capability: str, mode: str | None) -> str:
    common = ("JS variables persist in this capability/mode. Reassign existing names instead of declaring them again. Await every action. "
              "Use top-level await, never top-level return. Await async IIFEs themselves. "
              "Use nodeRepl.write(value) and await nodeRepl.emitImage(bytes) for output. "
              "An action error skips later lines in the cell. After errors, timeouts or cancellation, observe in a separate cell before deciding whether to retry. "
              "Reset clears JS and refs, not application changes. "
              "Use cua.rewriteDocumentation() to read this manual again.\n")
    if capability == "cua" or mode == "managed":
        from box_agent._vendor import mac_cua
        source = Path(mac_cua.__file__).with_name("cua_api.md").read_text()
        # Include the pinned parser contract without exposing upstream browser-harness APIs.
        shortcuts = source.split("## CUA API\n\n", 1)[1].split("All methods are asynchronous:", 1)[0]
        if mode == "managed":
            shortcuts = shortcuts.replace("Use `typeText` for exact text.", "Use `tab.fill(ref, text)` for exact text.")
        common += shortcuts
        common += ("Do not pass an options object or a numeric modifiers argument. "
                   "InvalidArguments from pressKey means that key was never sent; "
                   "earlier actions in the same cell can already have taken effect.\n")
    if capability == "cua":
        # Import the App contract and its subsections. Recovery belongs to the host.
        app_section = source[source.index("## App API\n"):].split("\n## ", 1)[0]
        # Adapt the upstream example to the persistent binding introduced below.
        app_section = app_section.replace("TextEdit.", "app.").replace(
            "const state = await app.getAXState({disableDiffing:true});\n"
            "const windowMenuId = cua.axElementId(state, 'menu bar item \"Window\"');\n"
            "await app.click(windowMenuId);",
            "await app.click(cua.axElementId(\n"
            "  await app.getAXState({disableDiffing:true}), 'menu bar item \"Window\"'\n));",
        )
        return common + r"""
## Native App workflow

CUA uses cua_repl_js and cua_repl_reset. For web tasks use browser-use.
Choose the call format from the functions offered for this request.

- **Direct call.** If the target itself is listed as a callable function, pass its input object directly.
- **Via `call_tool`.** If the route specifies `call_tool`, copy its current `tool_ref`.
  Build the target input from its schema and serialize it once into `arguments_json`.
  Send exactly those two fields to `call_tool`.
- **Search first.** If there is no direct function and the reference or its schema is missing or stale,
  search by target name, e.g. `tool_search` with `{"tool_names":["cua_repl_js"]}`. Use the returned route on the next model step.

For example, to read an already bound App, the arguments to `call_tool` are:

```json
{"tool_ref":"<returned tool_ref>","arguments_json":"{\"code\":\"await app.getAXState();\",\"title\":\"Read window\"}"}
```

The public schema requests a JSON string. Decoded JSON objects are accepted for
compatibility; other value types give `Invalid arguments_json`. Putting target
fields at the outer level gives `unexpected outer fields` when both required
fields are present. These errors occur before JS runs. Keep the valid reference
and correct the arguments as shown above.

For a direct call to `cua_repl_js`, pass the same input as an object:

```json
{"code":"await app.getAXState();","title":"Read window"}
```

If identifying the application first, run only `await cua.listApps()` in that
cell. Initialize the App in a separate cell using the observed name or bundle ID.

```js
var targetApp = 'TextEdit'; // Use the name or bundle ID requested for this task.
var app = await cua.getApp(targetApp);
```

```js
await app.listWindows();
await app.getAXState({disableDiffing: true});
```

`app.listWindows({emit?})` returns window records with `id`, `title`, `bounds`,
`layer`, `isActive` and, when available, `isFocused`. It observes windows without
switching them. Window IDs cannot be used as AX element IDs.

`listWindows()` is inventory only. On WindowChanged or AttachmentUnverified during
input, keep app. In the next cell only run `await app.getAXStateAndScreenshot({disableDiffing: true})`.
Check the document, attached panel and focus. If the intended control is verified,
focus it if needed and read back before continuing. In Finder's Go to Folder panel, use
a verified writable path field and read back its value. If only a floating image
is visible and AX still exposes no verified input target, stop and report the panel.
Switching to paste, Escape or reset does not establish focus.

- A failed cell can reserve `let`/`const` names even after the failing statement.
  Do not replay its declarations. Assign existing variables, or prepare repeatable
  temporary data with `var` in a separate cell before GUI actions.
- `WindowChanged` during getApp: in a new cell run only `app = await cua.getApp(targetApp)` with the same target. Verify the returned window title or menu before sending input.
- For text entry, check the intended document and focused editor in AX. If necessary, click its fresh AX ID and observe focus. Once focused, use `await app.typeText(text)` or `await app.paste(text)`, then read back the contents with `await app.getAXState({disableDiffing: true})`. Use `app.setValue(id, text)` for a verified writable AX field.
- `StaleElement` or target missing from an AX diff: read full AX with
  `await app.getAXState({disableDiffing: true})`. Select an ID from that result.
- On TargetUnverified during an AX click, this input was refused. Read full AX and
  verify the window and control. If AX says `Options only; no on-screen menu opened`,
  use a current enabled menu item ID or press `Escape` to leave. If the refreshed
  item is still refused, stop clicking it. Only in a visibly open menu with an observable highlight, navigate
  with `await app.pressKey("Down")` or Up and read back each change. Once the
  desired item is highlighted, press Return and check the parent dialog's value.
- For Finder inline rename, keep focus in the observed editor for the selected
  file. With the filename stem selected, use `await app.typeText(newStem)`.
  Read full AX to verify the edited name and extension before Return, then
  check the file listing. If the editor disappears or its owner changes, stop
  input and observe Finder again. Clicking the main window can end editing.
- `app.click(target)` defaults to one left click. For an ordinary AX ID, use a
  single left, right or middle click, or a left double-click with `{clickCount: 2}`.
  For an application menu AX ID, use one left click on an enabled item.
  A coordinate click also accepts pointer options such as `{mouseButton: "right"}`.
- **Ordinary window.** Measure from the top-left of the current original CUA
  screenshot in pixels. A button at pixel `[1200, 300]` in a 1600 × 1000 image
  takes `await app.click([1200, 300])`, even when `app.listWindows()` reports
  800 × 500. Do not divide by 2 or add the window's desktop origin. If you used
  a crop or resized preview, map the point back to the original image once.
- **Verified attached menu.** When the screenshot covers exactly the menu,
  measure from its top-left. Multiply x by menu width / image width and y by
  menu height / image height, using the reported menu bounds. With a 328 × 308
  image and 164 × 154 menu bounds, pixel `[164, 230]` takes `await app.click([82, 115])`.
  If the image includes the parent dialog or padding and the mapping is unclear,
  use a verified AX item or navigate by a visible keyboard highlight.
- After a click, check fresh AX or a screenshot for the intended change, such as
  the selected tab or the new dialog title. If it is present, continue from there.
  If another view opened, use a verified control to return when needed. Observe
  the intended view again and locate the control by a fresh AX ID or on the new
  image before retrying. If the target is still ambiguous, report what you see.
- For a coordinate click after Escape, end the first cell with
  `await app.pressKey('Escape'); await app.getScreenshot();`. Read the new image,
  then choose the point and click it in the next cell. For example, re-locate the
  slide thumbnail and verify the resulting page number after clicking.
- For scrolling, use `await app.scroll(axId, 'up', 4)` with the content area's
  latest numeric AX ID. In an ordinary window, a point has type
  `Vec2 = [x: number, y: number]`: use `await app.scroll([x, y], 'up', 4)`
  with the two numbers observed on the current screenshot.

""" + app_section + """

## Output and recovery

Observations emit available text and images by default. With `emit:false`, use
`nodeRepl.write(value)` for saved text or `await nodeRepl.emitImage(bytes)` for a
still-current capture. `getScreenshot()` can throw when capture is unavailable.
`getAXStateAndScreenshot()` can return only `{state}` if only AX is available.
Image delivery requires screenshot feeding and a model with image input.
If only AX text, a path or dimensions are visible to the model, use the AX
state or read fresh AX. Continue with a current AX ID or a shortcut whose target
and effect you can verify. If the step requires pixels and you cannot see the
current image, stop and report that limit. Use `await cua.rewriteDocumentation()`
to recover the manual while the session is still active.

- `Coordinates require a current screenshot of this window` means the click
  was blocked before sending input. Any screenshot after the rejected click
  in that cell was skipped. Run only `await app.getScreenshot()` or
  `await app.getAXStateAndScreenshot()` in the next cell, then pick a point
  from the new image. An intervening AX-only read, input or window switch requires a fresh image.
- If a single left AX click throws an error reporting `AXPress` returned
  `-25204`, the cell stops and the click may have taken effect. In the next cell use
  `await app.getAXState({disableDiffing: true})` or
  `await app.getAXStateAndScreenshot()`. For example, if Excel's Sort dialog
  is open, continue with its fresh controls. Consider clicking again only
  when the observation establishes the action did not take effect. If the
  evidence is ambiguous, inspect further.
- If a left AX double-click emits an `AXOpen` warning, the cell continues
  even though the effect is unknown. Put the double-click in its own cell.
  Read back the window before sending more input or deciding whether to retry.
- If `app.paste(text)` fails, the clipboard may have changed and the text may
  already be in the target field. Observe that field in a new cell using full AX
  or the current screenshot before sending any further input. Do not repeat
  the paste. If the field cannot be verified, report the uncertainty.
- The timeout covers the whole cell (default 60 seconds, maximum 120).
  If the error says `Session reset`, initialize the intended App in a fresh
  cell and read its initial AX to see which earlier actions took effect.
- For explicit reset, invoke `cua_repl_reset` using the same routing rules, with
  target input `{}` (use `"arguments_json":"{}"` through `call_tool`). Rebind app and inspect the
  current window or menu. Open documents and prior edits survive reset.
"""
    managed = r"""
## Managed browser workflow

Inspect the supported methods with `nodeRepl.write((await cua.getState({emit: false})).browsers[0].tabMethods)`.
This is the managed API inventory; the connection is checked on dispatch. Both
`getTab('current')` and `getTab(id)` return a Tab. Read rendered snapshot text
from `(await tab.getState({emit: false})).dom.text`. For title and URL inspect
the matching row from `await browser.listTabs()`.

On a compatible host, consecutive reads of the same document can show `DOM: diff`
with changed lines or `DOM: unchanged`. Refs still present in the latest full
observation remain usable after the refresh, even when omitted from the diff.
Use `await tab.getState({disableDiffing: true})` to locate controls in the full
snapshot. A new document, including a reload at the same URL, expires old refs.
Hosts that cannot verify document identity return full snapshots and new refs.

Starting with an existing `tab`, assign the result of opening the next page:
`tab = await browser.newTab(url)`. Use that returned handle for the new page.
Opening or closing a tab expires previously listed managed IDs and handles.
A click or selection can update the same tab's URL. Continue with a new snapshot.
An independent redirect, new tab, or ambiguous navigation can change the inventory. On `StaleTab` or
`HandleScopeMismatch`, list again and bind the intended page by its fresh ID.
First inspect `await browser.listTabs()`. Compare the new URL, title and active
status with the intended page. Substitute its newly observed URL in this example:

```js
await (async () => {
  const rows = await browser.listTabs();
  const matches = rows.filter(row => row.url === 'https://example.com/');
  if (matches.length === 1) {
    tab = await browser.getTab(matches[0].id);
  } else {
    nodeRepl.write(rows);
  }
})();
```

Continue only after the binding displays the intended page. With zero or
multiple matches, inspect the inventory before choosing a target. A file
created on disk may still need to be opened in the browser. `getTab(id)`
selects the page and displays its snapshot. Use an element ref from that
snapshot. After an explicit `await tab.activate()`, use `await tab.getState()`
to obtain a fresh ref. After closing the page with `await tab.close()`,
relist before returning to an earlier page.

Fixed handles require host-owned Page identities, checked again at dispatch.
Navigation in the same Page preserves the binding; closing and replacing it
invalidates the old handle even at the same URL. On StableTabIdentityUnavailable
or AmbiguousTab, use the compatible managed_browser_tabs inventory and managed
tools with its fresh index. Do not use the rejected handle for input. A stock
backend cannot support fixed handles or newTab. The 'current' handle follows the active page.
After a focus change, check the page and take a fresh snapshot before using refs.

Use `await tab.back(); await tab.getState();` to return through this tab's
history. Read the snapshot before picking the next ref.

- `await tab.waitForText('Ready')` waits until matching text is visible.
  `await tab.waitForText('Loading', {state: 'hidden'})` waits until it is hidden
  or absent. The current cell's timeout applies. Read a new snapshot if acting next.
- `await tab.selectOption(ref, 'value')` picks an option in a native select;
  pass an array of strings for a multi-select. Use a fresh select ref.
- `await tab.click(ref, {button: 'right'})` uses the right mouse button.
  `doubleClick: true` requests a double click. `modifiers: ['Alt']`, for example,
  holds a modifier. Options allow left/right/middle and Alt/Control/ControlOrMeta/Meta/Shift.
- If an action reports a page dialog in `Modal state`, use the same tab in
  the next cell, including a current-tab handle when the host verifies the same
  page and dialog. On `DialogTabRequired`, list the tabs, identify the original
  page and bind its fresh ID. Binding displays the pending modal in place of the
  blocked snapshot. Verify the message, then handle the observed page dialog
  with `await tab.handleDialog({accept: false})` to dismiss it, or `{accept: true,
  promptText: 'text'}` for a prompt. Follow the user's intent before accepting;
  observe the page again afterwards. A file chooser uses uploadFile instead.

The desktop host controls panel visibility in either launch mode and can retain
profile cookies across a reset. Verify presentation and login state before reporting them.
When human verification is visible, leave the page open and wait for the user. If the headless
page cannot be shown and switching resets the session, reopen only the original navigation URL.
Never replay the click, form submission or purchase that led to the challenge. After user
confirmation, take a fresh snapshot in the same browser before continuing.

Use tab.hover(ref), tab.pressKey('super+a') (Command+A on a Mac), and tab.scroll({deltaY: 450}).
Tab rejects fn, F1–F12, Caps Lock and standalone modifier keys. Use tab.fill(ref, text)
for exact text in a managed input. For example, tab.pressKey('a', {modifiers: 4})
raises InvalidArguments before input; use tab.pressKey('super+a') to select all.
Use at least one nonzero wheel delta. Optional x and y together move the mouse
before scrolling, using observed page coordinates. waitForText accepts only the
state option; set a longer cell deadline with the tool's timeout_ms if needed.
Use tab.evaluate('() => document.title') to execute JS in the page and return its
result. Even read-only evaluate expires element refs. Run
`await tab.evaluate('() => document.title'); await tab.getState();` and select
the new ref for the next click. To read price lines, preserve both newline and
regex escapes across the REPL and page JavaScript parsers:

```js
await tab.evaluate(String.raw`() => {
  const lines = document.body.innerText.split('\n');
  return lines.filter(line => /^\d+\s*元$/.test(line.trim()));
}`);
```

Check the returned values before reporting prices. Use `tab.uploadFile(ref, 'relative/file.txt')` for an observed chooser
control. If the error says a file chooser is already open, call
`tab.uploadFile(null, path)` on the same tab before taking a new snapshot. Do not
click the chooser again. Supply a path or paths in the workspace selected by the user.
Use `tab.getScreenshot()` or `tab.getStateAndScreenshot()` for the visible viewport.
Both emit the image by default. Pass `{emit: false}` to use the returned
screenshot bytes without displaying them.
For BROWSER_VIEW_EMPTY check the intended task and host panel. Inspect layout with
`await tab.evaluate('() => [innerWidth, innerHeight]');`. For a zero viewport,
bring the view back into layout, verify positive dimensions and retry capture once.
With a positive viewport an empty surface, tile or output is a host capture
failure. Keep the page layout intact and report the capture error and only
AX-verifiable facts. For an offscreen target in a
nonzero viewport, scroll, observe and use the new ref before the next click.
""" if mode == "managed" else """
For active-tab work, bind `browser.getTab('current')`. Use `tab.getState()` for
a snapshot and `tab.fill(ref, text)` for an editable field. Use
`await tab.click(ref)` without click options in user mode. The 'current' handle
stays bound to the original tab when focus changes. On `tab_mismatch`, ask the
user to return to the original tab if available. Do not retry on another tab
or replay input automatically.
With a compatible Chrome extension, successive snapshots of the same document
may show `DOM: diff` or `DOM: unchanged`. A ref for a still-observed control
remains usable after refresh. Use `await tab.getState({disableDiffing: true})`
to locate a control missing from diff output. A reload or new document requires
a fresh snapshot and refs. Older extensions return full snapshots.
When asked to open a URL, use `await browser.openAndRead(url);` directly on the user browser.
It opens a new active tab and returns its Gateway extraction in one call. Use the returned
URL, title and body directly. This result does not assign `tab`. If the user also requested an authorized interaction, run only `tab = await browser.getTab('current');` in the next cell. Check the URL and title in that snapshot. If they match the intended page, use the target's fresh ref in the following cell; otherwise stop and ask. The compatibility method `tab.goto(url)` also opens
a new tab. On `url_mismatch`, report the redirect and ask before reading
the active page. For a current-page request compare the binding snapshot with the expected
URL and title first. If they differ, skip the body read and ask whether to
open the requested URL in a new tab.

For the current page's article or body, use `await tab.readText();` in a new cell
after binding `tab = await browser.getTab('current');`. It takes no arguments
and displays and returns the Gateway extraction. Check its `url` and `title`
before using the content; the runtime checks the bound tab before dispatch.
`mode: 'full'` provides `content`. If the Gateway returns `mode: 'chunked'`,
only the outline and available summary hint are shown. Report any partial
coverage indicated by `truncated` or `qualityWarning`. If the connector is
unavailable, report the error. Before a later element action, get a fresh snapshot.
"""
    current_page = "For the current page, bind it once: `tab = await browser.getTab('current');`."
    if mode == "managed":
        current_page += (" To open a requested URL in a new managed tab, use "
                         "`tab = await browser.newTab(url);` instead, with the requested URL string. "
                         "Choose one of these entries.")
        current_page += " For a known URL on a bound tab, use `await tab.goto(url); await tab.getState();`."
    return common + f"""
Browser only, mode={mode}. Use call_tool with the browser_repl_js tool_ref from
the current tool description. If missing or expired, use tool_search and call
the returned reference on the next step. Put mode and code inside arguments_json.
If a legacy interface only offers names, use the offered name.

In a fresh REPL, initialize `var browser = await cua.getBrowser('{mode}'); var tab;`.
Use these names separately in both modes. When resuming an existing alias, use
the name that succeeded in this mode.
The current mode's `browserMethods` and `tabMethods` are listed by `await cua.getState()`.
If that initialization just displayed this manual, continue with the existing browser.
{current_page}
A tab binding displays its snapshot (or the pending dialog for a named managed tab). With a snapshot, in the next cell use the existing tab
and the exact ref string shown for the intended control: `await tab.click(ref)`
or `await tab.fill(ref, text)`. Verify the result with `await tab.getState()`.

For a field, fill directly. Clicking first invalidates the ref even in the same cell.
On StaleObservation, in a new cell run only `await tab.getState()` on the intended page.
Read that result before choosing the target for the next cell. If an inline diff
omits the target, use `await tab.getState({{disableDiffing: true}})` to locate it.
If the tool shows a head/tail preview and the target is missing, use
an awaited async function to read `await tab.getState({{emit: false}})` and
print only the matching controls and refs.
In managed mode filter `state.dom.text` by line. In user mode filter
`JSON.parse(state.dom.text).data.elements` by name or role. Use the confirmed ref
in the next cell.
Refreshing the snapshot cannot update a ref literal already written in the cell.
Keep temporary names in local scope. Inspect partial effects before resuming a failed cell.

Keep using tab across cells. Reassign an existing name only to change the binding.
After click, fill or goto, observe again before the next ref action.
Use the new snapshot to locate the target. Backends without stable
document identity issue new refs on each snapshot. In managed mode, use the
latest ref for input fields and links even when their displayed names stay the
same. A hidden input type or missing link destination prevents safe ref reuse.
Click and fill take only observed opaque r_ refs as targets. Click/fill return undefined.
App APIs and dedicated submit are unavailable.
Do not use click to bypass a required submit authorization.
Existing tools on the same backend remain available for capabilities absent
from this REPL. Before starting such work, discover the exact schema: user
browser_read_section can consume an outline result's session_id and section IDs;
browser_connector_submit requires confirmed=true and explicit authorization;
managed tools provide full-page screenshots, network inspection, dragging and
run_code. Preserve the selected mode/session and take fresh observations/refs
when changing interfaces. Never replay an uncertain input through another tool.
Two modes have separate variables and observations. User cookies remain in the
real browser; managed does not inherit them. After an error verify the outcome in
the selected channel. Follow Web Access Routing for any route change, respecting
explicit browser choices, state dependencies and access restrictions. Bind fresh
tabs and refs in the new channel. User-owned final action constraints still apply.
""" + managed
