# Mattdaemon Browser Agent - tool roadmap ("a colleague in a browser")

Goal: the agent can do any browser task an office employee does - log in, reset a
password, fill forms, work in spreadsheets, copy/paste between apps, move images
and files, move data between systems.

Ground rule (from the user, 2026-10-20): **look things up in the terminal, use the
browser only for the action.** Facts, translations, lists, API data = Claude Code
tools. The browser tools below exist to *act*.

Status key: ✅ have it · 🟡 partial · ⬜ missing

## What we have today

| Tool | Status | Note |
|---|---|---|
| `navigate`, `newtab`, `tabs`, `use`, `reload` | ✅ | |
| `snapshot` (interactive element index e1..eN) | 🟡 | top frame only, no shadow DOM, no cross-origin iframes |
| `click`, `type` (synthetic DOM events) | 🟡 | ignored by canvas apps (Sheets/Docs/Figma), React-controlled inputs flaky |
| `read` (page text) | 🟡 | hard cap 20k chars, no paging |
| `paste` (synthetic ClipboardEvent) | ✅ | works in Google Sheets incl. TSV blocks |
| `screenshot` | 🟡 | bridge only, not exposed as a CLI verb, visible area only |
| `record` / `replay` skills, self-heal | 🟡 | records click/type/navigate only, not paste/keys |
| `reload-ext` | ✅ | no more manual reloads |
| rules, approvals, audit, kill switch, tunnel | ✅ | |

## Tier 0 - the foundation (unlocks most of everything else) - ✅ BUILT 2026-10-20

Built in `extension/cdp.js`. CLI: `key`, `insert`, `mclick [--double|--right]`,
`hover`, `drag`, `scroll [--at]`, `scroll-to`, `shot [--full|--ref|--labels]`,
`dialog accept|dismiss|status`, `upload`, `detach`. Smoke-tested in real Chrome
(click, type, double-click, confirm dialog, HTML5 drag, file upload, full-page
shot). Bonus: the bridge now looks up a ref's name *before* the destructive gate,
so `click e7` on "Delete account" is caught even when sent by ref only.

One decision: **add the `debugger` permission** (Chrome DevTools Protocol). Stock
Claude in Chrome does the same. It gives *trusted* input that every site accepts.
It shows Chrome's "is being debugged" banner while attached. Needs the user's OK -
the auto-mode check blocked it once.

| Tool | What it does | How |
|---|---|---|
| `mouse click x,y` / `dblclick` / `rightclick` / `hover` | real mouse at coordinates or on a ref | `Input.dispatchMouseEvent` |
| `key` incl. combos (`cmd+c`, `cmd+shift+v`, `ctrl+home`) | real keyboard, shortcuts | `Input.dispatchKeyEvent` |
| `insert-text` | type any text (incl. emoji/Thai) into whatever has focus | `Input.insertText` |
| `drag from -> to` | drag-and-drop (cards, rows, images, sliders) | mouse down/move/up + `Input.dispatchDragEvent` |
| `scroll` (page / element / until visible) | | `Input.dispatchMouseEvent` wheel |
| `screenshot` full-page / element / with ref overlay | the model *sees* the page; numbered boxes map to refs | `Page.captureScreenshot` |
| `dialog accept/dismiss/answer` | alert/confirm/prompt/beforeunload without freezing | `Page.handleJavaScriptDialog` |
| `upload file -> input` | set files on `<input type=file>` with no OS dialog | `DOM.setFileInputFiles` |

## Tier 1 - perception and reliability - ✅ BUILT 2026-10-20

`snapshot` now covers every iframe (same- and cross-origin, refs like `f5212e2`)
and open shadow roots, uses `<label for>` / wrapping labels / aria-labelledby for
names, and reports states (checked, disabled, expanded, selected, required,
value, select options). CLI: `find <description>`, `read --offset/--limit`,
`tables [i]`, `wait text|gone|sel|sel-gone|ref|url|idle`, `assert text|value`,
`console [pattern]`, `network [pattern]`. Smoke-tested in real Chrome (typing
into a cross-origin iframe, clicking inside shadow DOM). Known limit: `upload`
and `shot --ref` are top-frame only.

| Tool | Why |
|---|---|
| `snapshot` v2: accessibility tree, iframes (`all_frames` + frameId routing), shadow DOM, roles/states (checked, disabled, expanded, selected) | today it misses anything in an iframe (payment forms, embedded editors, OAuth popups) |
| `find "<description>"` | "the Save button in the dialog" -> ref, without dumping the whole page |
| `read` v2: paging + `read-table` -> JSON/CSV | the 20k cap cut off Wikipedia; tables are what office work is made of |
| `wait-for` (text / element / URL / network idle / spinner gone) | the #1 cause of flaky automation is acting before the page is ready |
| `assert` (text present, field value equals) | verify each step instead of hoping |
| `console` / `network` read | debugging, and catching "saved" / error responses |

## Tier 2 - login and identity - ✅ BUILT 2026-10-20 (Chrome password manager)

Decision (user, 2026-10-20): **no own vault** - logins use the passwords saved in
Chrome's own password manager. The agent never stores or sees a password.
`login [--no-submit]` clicks the field, picks the saved login from Chrome's
autofill, handles two-step forms, submits, and if a code is asked for it stops
with `needs: "code"` - the terminal fetches the code (Gmail etc.), then
`insert <code>`. `session` = login page or logged in? `handoff "<msg>"
[--until-url|--until-text|--until-gone]` = Mac notification + wait for the human
(or `handoff-done`). Login popups (SSO/OAuth) are followed automatically and the
agent returns when they close. `where` = current tab. Real-browser tested:
session, popup follow, login stopping cleanly with no saved password. Not built:
own vault, TOTP generation (dropped with the vault).

| Tool | Notes |
|---|---|
| `login <site>` using a credentials vault | the model never sees the password: the bridge pulls it from SOPS/1Password/Keychain and types it via `insert-text`. Per-site entries + allowlist |
| `totp <site>` | generate 2FA codes from a stored TOTP secret |
| `email-code` / `email-link` | read the verification code or reset link from Gmail. Done in the **terminal** (Gmail MCP/API), then the browser just enters it - follows the ground rule |
| `forgot-password` flow | composed from the above: click "forgot" -> enter email -> `email-link` -> set new password (from vault, written back to vault) |
| `session-check <site>` | am I logged in? avoids re-login loops |
| `handoff` (CAPTCHA, passkey, SMS to a phone) | pause, ping the user (Telegram broker already exists), resume when they're done |
| `popup` follow | OAuth/SSO opens a new window - auto-target it, return when it closes |

## Tier 3 - forms - ✅ BUILT 2026-10-20

`fill-form "Label=value" ...` (or `--file form.json`) matches each label to the
best field and fills it by kind: trusted typing for text/textarea, React-safe
`set_value` for native selects and date/time inputs, click-to-state for
checkbox/radio/switch, type-then-pick for autocomplete comboboxes, upload for file
inputs. Buttons are never clicked by fill-form - submit separately so the
destructive gate sees it. Primitives: `check <ref> [on|off]`, `choose <ref> <option>`,
`combo <ref> <text>`, `set <ref> <value>`. Real-browser tested on a 7-field form.

| Tool | Notes |
|---|---|
| `fill-form {label: value, ...}` | one call fills a whole form by label, not by ref |
| `select` / `checkbox` / `radio` / `toggle` | native and custom (ARIA) controls |
| `combobox` / autocomplete (type, wait, choose option) | Google Places, tag pickers, CRM lookups |
| `date-picker` | type-in first, calendar widget fallback |
| `rich-text` (Gmail compose, WordPress, Notion) | via `insert-text` + formatting shortcuts |
| `submit` behind the destructive gate | already partly in rules (`submit`, `send`, `pay`) |

## Tier 4 - clipboard, copy/paste, moving data - ✅ BUILT 2026-10-20

Real system clipboard via an offscreen document. CLI: `clip read`,
`clip write <text> [--html]`, `copy [ref]`, `cut [ref]`, `paste-clip [text|--file]`
(real Cmd+V), `select <ref>`. Copy uses the page's own Cmd+C, so Sheets puts
TSV on the clipboard. Not yet: images on the clipboard (images move via Tier 6
download/upload instead). Mac shortcuts (Cmd) assumed - the browser runs on the Mac.

| Tool | Notes |
|---|---|
| `clipboard read` / `clipboard write` (text, HTML, image) | real system clipboard via an offscreen document (`clipboardRead`/`clipboardWrite` permissions) |
| `copy` (selection / ref / range) -> `paste` elsewhere | true copy-paste between tabs and apps, keeps formatting |
| `select-text` / `select-all` in an element | needed before copy/cut |
| `move-data A -> B` recipe | read structured data (table/sheet range) from app A, transform in the terminal, write to app B |

## Tier 5 - spreadsheets and doc apps - ✅ BUILT 2026-10-20 (Docs untested live)

Host-side macros (`host/macros.mjs`, one connection via `host/client.mjs`, every
step still rule-checked). CLI: `sheet goto|write|read|clear|format|formula|menu`,
`menu <path...>` for any app's menu bar, `doc replace|type`. Verified in the real
Thai-cities sheet: read A1:B3, write D1:D2, read back, clear. Also: content
script is injected on demand into tabs opened before an extension reload.

| Tool | Notes |
|---|---|
| `sheet goto <A1>` | via the Name Box (real keyboard) - today we can only paste at the current cell |
| `sheet read <range>` | prefer terminal (Sheets API / CSV export URL); browser read only as fallback |
| `sheet write <range> <tsv>` | goto + paste (paste already proven) |
| `sheet` ops: insert/delete rows/cols, new tab, sort, filter, format, formulas | keyboard shortcuts + menus |
| Excel Online / Airtable / Notion tables | same pattern, per-app adapter |
| Google Docs: goto heading, insert text, find & replace | |

## Tier 6 - files and images - ✅ BUILT 2026-10-20

Downloads land in `~/Downloads/Mattdaemon/`. CLI: `download <url|ref> [--name f]`,
`save-image <ref>`, `click-download <ref>` (arms a listener, clicks, returns the
saved path), `drop <ref|x,y> <files...>` (drag files in "from Finder"),
`upload <ref> <files...>`, `move-image <srcRef> <toTabId> <targetRef>` (download
then upload/drop in another tab), `pdf [file.pdf]`. Upload and drop always need
approval outside autopilot. Images (`img[alt]`) are now in the snapshot. Real-
browser tested end to end. Fixed on the way: a result field named `id` could
overwrite the message id (replies were lost) - the envelope now always wins.

| Tool | Notes |
|---|---|
| `download` + wait for completion -> path | `downloads` permission; know where the file landed |
| `upload` (from a local path or a just-downloaded file) | `DOM.setFileInputFiles` |
| `drop-file` onto a drag-and-drop zone | Media libraries, Drive, WordPress, Canva |
| `move-image A -> B` | download (or copy image) from A, upload/paste into B |
| `save-image` from page (`<img>` src or element screenshot) | |
| `pdf` (print page to PDF) | `Page.printToPDF` |

## Tier 7 - tabs, windows, multi-app work - ✅ BUILT 2026-10-20

Also built: `back`, `forward`, `stop`, `close-tab [id]` (only tabs the agent
opened; `--force` for others, which needs approval outside autopilot),
`window new [url] [--dedicate] [--focus]`, `window size <w> <h>`,
`window max|min|normal`. Work in a background tab without stealing focus is
covered by CDP input (Tier 0) and the Sheets focus fix.

**Dedicated browser/window (user request):** click the Mattdaemon icon in a
window -> badge "ON", the agent only works in that window and groups its tabs in
a green "Mattdaemon" tab group. Click again to release. Several browsers or
profiles can be connected at once (each extension has its own id + brand +
label); commands go to the dedicated one. CLI: `browsers`, `use-browser
<label|brand|id|auto>`, `name-browser <label>`, `dedicate [off]`.

| Tool | Notes |
|---|---|
| `close-tab`, `tab-group` (agent works in its own group), `window` new/resize | keep the agent's tabs separate from the user's |
| work in the background tab without stealing focus | today Sheets lost focus when Chrome was in the background |
| `back` / `forward` / `stop` | |

## Tier 8 - learning, speed, oversight - ✅ BUILT 2026-10-20

Skill format v2 (`host/steps.mjs`): recording now captures trusted clicks,
hover, typing, keys, paste, select/date values, waits, scroll, back/forward -
each element step stores a durable locator (selector + name) and self-heals by
name on replay. `skill-param <skill> "<example value>" <param>` turns the value
used while teaching into `{{param}}`; `replay <skill> --param k=v` or
`--rows file.csv [--continue]` runs it once per row. `skill-risk <skill>
read|write|money`: read = may not act, money = a human approves every action,
even in autopilot. `audit-shots on` = screenshot after every action;
`npm run audit` writes an HTML page with them. Right-click the toolbar icon:
**Take over** (pauses the agent, badge YOU) / **Give back**. Real-browser
tested: taught a form flow once, ran it over 3 CSV rows, promoted to REPLAY.
Not built: GIF export (screenshots instead - no encoder dependency), drag
recording.

| Tool | Notes |
|---|---|
| record v2: captures keys, paste, drag, uploads, waits | so the teach-then-fast loop covers real office tasks |
| parameterised skills (`replay invoice-entry --customer X`) | one taught flow, many inputs |
| loops over rows ("for each row in sheet, do X") | the bulk of office work |
| GIF / step screenshots in the audit | review what it did |
| live "take over" / "give back" button in the extension popup | human steps in mid-task |
| per-skill risk level (read-only / writes / sends money) | maps onto the existing approval modes |

## Tier 9 - "Watch me" (learn from the human) - ✅ BUILT 2026-10-20

Right-click the toolbar icon -> **Watch me** (badge REC), or `watch [name]`. Do
the task yourself in the browser; your real clicks, committed text, select/date
changes, Enter/Tab/Escape and typed URLs become a skill. **Stop watching** /
`watch-stop` shows what was recorded. Password fields are never captured - the
step types `{{password}}`; give it at replay time
(`replay <skill> --param password=...`). Secrets are blanked as `[redacted]` in
the audit log and approval files (`insert --secret <text>` for direct typing).
Then `skill-param` + `replay --rows` as in Tier 8.

**v2 (after the first real test on Facebook):** clicks on unnamed things (chat
rows, feed items) are named by their visible text or nearest aria-label
("Jonas Berg" (row)) instead of a bare page position; position-only selectors
are marked weak, so replay finds them by name/text first. Each click gets a
picture (visible tab, cropped, green ring on the spot), and `watch-stop` writes
`out/watch/<skill>.html` - every step in plain words with its picture.

**Safety fix (incident 2026-10-20):** after an extension reload the agent had no
tab and fell back to the user's active tab (Facebook): it reloaded it and tried
to type test text there. Now the extension never acts on a tab nobody chose
(`no_target_tab`), and the bridge restores the agent's own tab after a reload.

## Suggested build order

1. **Tier 0** (debugger: mouse, keys, drag, screenshot, dialogs, upload) - one PR, largest unlock.
2. **Tier 1** snapshot v2 + wait-for + read paging - makes everything reliable.
3. **Tier 5** sheet goto/write + **Tier 4** clipboard - the spreadsheet/copy-paste use case.
4. **Tier 2** vault login + TOTP + email code + handoff.
5. **Tier 3** fill-form, **Tier 6** files/images.
6. **Tier 8** record v2 + parameterised skills + row loops.
