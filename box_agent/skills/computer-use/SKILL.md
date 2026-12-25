---
name: computer-use
description: "Operate native macOS applications with cua_repl_js or fixed native tools. Observe windows and controls through accessibility or screenshots, then use verified mouse and keyboard actions."
keywords:
  - 桌面控制
  - 打开计算器
  - 计算器
  - 原生应用
  - 操作飞书
  - computer-use
  - desktop application
---

# macOS Computer Use

## Choose how to do each step

Choose the shortest reliable way to complete and verify each step. Honor the
requested application, interface, and any GUI-only constraint. For batch work
or file edits, use file tools, shell commands, or an app's own CLI when they
can produce and verify the requested result within the session's permissions.
A file-only task may need no GUI actions.

Use the available native desktop tools when the task depends on the current window, a specified UI
action, or a visual check. Also use it when file tools and CLI cannot complete
or verify a step.
Reuse completed work when switching tools. If only an in-app check remains,
inspect the existing result in the requested app.

An observation that confirms an action's effect can also verify the requested
outcome. Reuse it unless a later action may have changed the result or the user
requested a separate check. Once all requested outcomes are confirmed, report
completion.

For example, to sort a CSV by expiry date, sort the complete rows with a script
and read back the saved file to check the header, row order, and associated
values. If the user also wants to see the first row in Excel, open the verified
file in Excel with CUA and read that row from the window. If the user asks to
sort using Excel's Sort dialog, perform the sort there.

Run shell commands through Box-Agent's `bash` tool outside the REPL. Keep GUI
work on the main agent, one action at a time. If CUA is unavailable or refuses
a required GUI action, report the unresolved step after the recovery checks
below. Do not use shell-driven clicks or keystrokes to bypass it.
Leave the requested files and application state in place and briefly report
what you verified and any remaining limitation.

## Start a REPL session

Choose the call format from the functions offered for this request.

If the session uses the raw Driver interface, call the offered `ensure_cua_ready`,
then discover the Driver actions. Follow their returned schemas and copy exact
`window_id`, `snapshot_id` and `element_token` values from current observations.
Do not translate App element IDs into Driver tokens or guess a missing ID.

For fixed App tools in macOS sessions without a CUA REPL, discover `get_app`, `get_state` and the
required action by exact name. These fixed native tools use the same Driver and
observation rules without executing local JavaScript. Call `get_app` with the
intended app, observe it with `get_state`, and use the current element ID for an
action. Use `get_state(screenshot=true)` before addressing screenshot pixels.
After an action or uncertain result, observe again before continuing. Use the
schemas returned by discovery; do not convert these calls into REPL code.
An explicit CUA or MCP disable also disables this path. A local JS opt-out stays
in effect. The remaining API examples describe sessions offering `cua_repl_js`.

- **Direct call.** If the target itself is listed as a callable function, pass its input object directly.
- **By name.** For discovered tools follow `tool_search`. When `call_tool` accepts `name` and
  `arguments`, pass the exact name and the input object under `arguments`.
- **By reference.** Only when `call_tool` requires `tool_ref`, copy its current `tool_ref`.
  Build the target input from its schema and serialize it once into `arguments_json`.
  Send exactly those two fields to `call_tool`.
- **Search first.** If there is no direct function and the tool definition is missing or stale,
  search by target name, e.g. `tool_search` with `{"tool_names":["cua_repl_js"]}`. Use the returned route on the next model step.

The reference-based interface uses this example for an already bound App.

```json
{"tool_ref":"<returned tool_ref>","arguments_json":"{\"code\":\"await app.getAXState();\",\"title\":\"Read window\"}"}
```

Only this reference-based interface requests a JSON string. Decoded JSON objects are accepted for
compatibility; other value types give `Invalid arguments_json`. Putting target
fields at the outer level gives `unexpected outer fields` when both required
fields are present. These errors occur before JS runs. Keep the valid reference
and correct the arguments as shown above.

For a direct call to `cua_repl_js`, pass the same input as an object:

```json
{"code":"await app.getAXState();","title":"Read window"}
```

If discovery or Driver access fails, report the blocker for the required GUI step.

In a fresh session and after reset, initialize in its own cell:

```js
var targetApp = "TextEdit"; // Use the application requested for this task.
var app = await cua.getApp(targetApp);
```

Read the operation manual and initial accessibility (AX) state before acting.
To identify the application first, make the first cell only `await cua.listApps()`
or `await cua.getState()`. Bind it in the next cell using its observed name or
bundle ID. `cua.getApp()` also accepts an absolute installed `.app` path.
Reuse the same App reference across its windows. Update `targetApp` when the
task moves to another app. To switch apps or bind a restarted process, reassign
`app = await cua.getApp(targetApp)`, then check the returned window.
For Office or WPS work that needs the app, also read `office-gui-basics`.

## App API

Await calls that observe or act on the app. `Vec2` is a pair of numbers
`[x, y]`. Observation methods accept `{emit?: boolean}`. AX observations also
accept `{disableDiffing?: boolean}` to request a full tree.

| Method on `app` | What it returns or does |
| --- | --- |
| `listWindows({emit?})` | Lists window records, including IDs and titles, without switching windows. |
| `getAXState({emit?, disableDiffing?})` | Returns the current AX text, usually a diff after the first observation. |
| `getScreenshot({emit?})` | Returns image bytes or throws if the capture is unavailable. |
| `getAXStateAndScreenshot({emit?, disableDiffing?})` | Returns `{state, screenshot?}`. If only AX is available, returns `{state}`. |
| `click(idOrXY, {mouseButton?, clickCount?})` | Defaults to one left click. For an ordinary AX ID, use a single left, right or middle click, or a left double-click with `{clickCount: 2}`. For an application menu AX ID, use a single left click on an enabled item. For a point `[x, y]` from the current screenshot, pass pointer options as needed, e.g. `{mouseButton: "right"}`. |
| `drag(fromXY, toXY)` | Drags between points from the same current screenshot. This uses foreground input. |
| `pressKey(key)` | Sends one key or shortcut string to the verified keyboard target. |
| `setValue(id, value)` | Replaces the complete value of a current writable AX control with a string. |
| `typeText(text)` and `paste(text, {format?})` | Insert text at the current focus. For paste, omit the format or use `"text"`. Paste changes the shared clipboard. |
| `scroll(idOrXY, direction, pages = 1)` | Scrolls an AX content element or a point in an ordinary window. Directions are `up`, `down`, `left`, and `right`. Pages are integer Driver steps from 1 to 50. |

Use one nonempty string for `pressKey`, such as `"Return"`, `"super+a"`, or
`"shift+Left"`. Join modifiers with `+`. `super` means Command. A second
argument or unknown key triggers `InvalidArguments` before the key is sent.
Use `typeText()` or `paste()` for exact text.

## Observations and targets

- When several windows could match, use `await app.listWindows()` for inventory and
  `await app.getAXState({disableDiffing: true})` to read the current one. Window
  IDs identify windows. Clickable element IDs come from the AX tree.
- After input or a target switch, read AX again before the next action that uses
  an element ID, even for the same control in the same JS cell. Resolve the
  control in that observation.
- `cua.axElementId(state, description)` requires exactly one match for the full
  text after the numeric ID, including the role, label and any `Actions:` suffix.
  - `found 0`: check the exact wording in the current tree. If you have only a
    diff, read `await app.getAXState({disableDiffing: true})` to locate the target.
  - `found 2` or more: use the parent container and neighboring rows in the full
    tree to identify the intended control. Use its numeric ID from that same
    observation. If the target is still ambiguous, leave it untouched.
- If AX says `Window: none` and shows an app menu, use the observed menu IDs and
  refresh AX after opening a menu or submenu. No window screenshot is expected.
- When a dialog opens or closes, or the app switches views, inspect the resulting
  window and focus before sending input that depends on the new view.
- Before typing or pasting, confirm focus in the intended window. If necessary,
  click the editor by its fresh AX ID and read back focus.
- For Finder inline rename, confirm the intended file and keep focus in the
  rename field with the filename stem selected. Use `await app.typeText(newStem)`.
  Read the full AX state to verify the value and extension before Return, then
  confirm the filename in the file listing. If the editor closes or the selected
  file changes, stop input and observe again. Clicking the main window can end
  inline editing.

### Example: Create a TextEdit document

After binding TextEdit, check its windows and any sheets or floating panels.
If the application menu is the only observed surface, choose File > New using
fresh menu IDs. Otherwise, when the intended window is ready for input, use
`await app.pressKey("super+n")`. Read full AX to confirm the new document and
that the editor has focus. In the next cell enter the requested text and verify
the result:

```js
await app.typeText("Please confirm the headcount by Friday.");
await app.getAXState({disableDiffing: true});
```

## Screenshots and coordinates

Use `await app.getAXStateAndScreenshot()` when you need both controls and an
image. Read the visible CUA screenshot directly. Use `inspect_images` to view a
crop only when a specific detail needed for the next action or answer is unclear
in the original.

- **Ordinary window.** Measure from the top-left of the current original CUA
  screenshot in pixels. A button at pixel `[1200, 300]` in a 1600 × 1000 image
  takes `await app.click([1200, 300])`, even when `app.listWindows()` reports
  800 × 500. Do not divide by 2 or add the window's desktop origin. If you used
  a crop or resized preview, map the point back to the original image once.
- **Verified attached menu.** When the screenshot covers exactly the menu,
  measure from its top-left. Multiply x by menu width / image width and y by
  menu height / image height, using the reported menu bounds. With a 328 × 308
  image and 164 × 154 menu bounds, pixel `[164, 230]` takes `await app.click([82, 115])`.

For other verified attached surfaces, pass `click` a point relative to the root
window's top-left `[0,0]`, in the units of its reported bounds. The Adapter adds
its desktop offset. If you cannot locate the point in that frame, use a verified AX control.
Dragging and coordinate-based scrolling on attached surfaces are unsupported.

Before a coordinate action, refresh the screenshot if input, an AX-only observation,
or a window change intervened. Choose the point from the image you can see.
A screenshot alone does not refresh AX IDs. If a menu item cannot be mapped
to the reported bounds, use a verified AX control or an observable keyboard
highlight. For a coordinate click after Escape, use
`await app.pressKey('Escape'); await app.getScreenshot();` in one cell and choose
the point from the new image in the next cell.

After a click, check fresh AX or a screenshot for the intended change, such as
the selected tab or the new dialog title. If it is present, continue from there.
If another view opened, use a verified control to return when needed. Observe
the intended view again and locate the control by a fresh AX ID or on the new
image before retrying. If the target is still ambiguous, report what you see.

Prefer the latest AX content element for scrolling. To scroll by position in
an ordinary window, use `await app.scroll([x, y], 'up', 4)` with the two numbers
from the current screenshot.

## Output and recovery

Observations emit available text and images by default. With `emit: false`, use
`nodeRepl.write(value)` for saved text or `await nodeRepl.emitImage(bytes)` for
a still-current capture. Image delivery requires screenshot feeding and a model
with image input. If you see only AX text, a path or dimensions, use the returned
AX state or read fresh AX in a new cell. Continue with a current AX ID or a
shortcut whose target and effect you can verify. If the step
requires pixels and you cannot see the current image, stop and report that limit.
To read the manual again in the current session, use `await cua.rewriteDocumentation()`.

Use top-level `await` and leave out top-level `return`. A failed cell can have
applied earlier actions and can reserve `let` or `const` names. Reassign an
existing `let` or `var` binding. If you need to replace a `const`, declare a
fresh name and use it in later cells. Use `var` for new temporary names you
expect to declare again.
If an action fails, later lines in that cell, including any observation, are
skipped. Observe from a separate cell before deciding what to repeat. Keep GUI
calls sequential and within the active cell.

| Result | Recovery |
| --- | --- |
| `WindowChanged` during initialization | In a new cell rebind the intended application with `app = await cua.getApp(targetApp)`. If `app` was declared with `const`, bind a fresh name. Confirm the returned state before acting. |
| `WindowChanged` or `AttachmentUnverified` during an action | Keep `app` and run only `await app.getAXStateAndScreenshot({disableDiffing: true})` in the next cell. Identify the intended window or panel and its focused control. If the observation shows only a tooltip or menu, send input there only when it is the intended target and the receiving control is verified. If the intended receiver still cannot be identified, stop and report the panel or window you observed. |
| `StaleElement` or the target is missing from the diff | Call `await app.getAXState({disableDiffing: true})` separately and select a fresh ID. |
| `TargetUnverified` on an AX click | Input was refused. Read full AX and confirm the window and control. If AX says `Options only; no on-screen menu opened`, use a current enabled menu item ID or press `Escape` to leave. If the same item is still refused, stop clicking it. Use `Down` or `Up` only in a visibly open menu with an observable highlight. Press `Return` when the intended item is highlighted, then read back the result. |
| `Coordinates require a current screenshot of this window` | The click was blocked. Run only `await app.getScreenshot()` or `await app.getAXStateAndScreenshot()` in the next cell, then select a point from the resulting image. |
| A single left AX click throws an error reporting `AXPress` returned `-25204` | The cell stops, but the click may have taken effect. In the next cell, run only `await app.getAXState({disableDiffing: true})` or `await app.getAXStateAndScreenshot()`. If the intended dialog is open, continue there. Retry only if the observation shows the click had no effect. |
| A left AX double-click emits an `AXOpen` warning | The cell continues even though the effect is unknown. Put the double-click in its own cell. Read back the window before sending more input or deciding whether to retry. |
| `app.paste(text)` fails | The clipboard may have changed and the text may already be in the target field. In a new cell, read back the target field with `await app.getAXState({disableDiffing: true})` or a current screenshot. Do not repeat the paste. If you cannot verify the field, report the uncertainty. |
| Timeout with `Session reset`, or a disconnected REPL | If disconnected, invoke `cua_repl_reset` using the same routing rules, with target input `{}` (use `"arguments_json":"{}"` only with `tool_ref`). Initialize the intended app in a fresh cell and check the effects of earlier actions. |

The timeout applies to the entire cell, including observations and focus
checks. It defaults to 60 seconds and accepts up to 120 seconds. Reset clears
JS bindings and observations. Open apps and document edits remain in place.
