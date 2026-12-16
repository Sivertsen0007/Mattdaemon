# Mattdaemon Browser Agent

<img src="extension/icons/icon-128.png" width="64" align="right">

Mattdaemon's hands in Chrome - the browser sibling of the Mattdaemon Mac app
(same robot, same dark/green identity). Our own browser-control agent: we own
the extension, the rules, and the harness.
Driven from the terminal today; from the VPS over a tunnel later.

Full plan + feasibility: `/.claude/plans/so-we-have-this-optimized-raven.md`.

## Inside Mattdaemon

Mattdaemon ships this agent and runs it for you: the code is copied to
`~/Library/Application Support/MLSuiteTerminal/browser`, the bridge starts with
the app, and Settings > Browser walks you through loading the extension once
(drag the folder onto chrome://extensions). After every app update Mattdaemon
reloads the extension in Chrome by itself. Claude and Codex reach it through
the MCP server `host/mcp.mjs` (Settings > Browser > Connect all agents).

## Why this exists

The stock "Claude in Chrome" works, but Anthropic owns its rules, harness and
speed. This gives us: our own permission rules (versioned here), a full audit
log, a kill switch, a learn-then-go-fast skill engine, and - the headline - the
ability to drive your *real, logged-in* browser from the VPS.

## Architecture

```
  terminal CLI  ─┐                         (M4) VPS task ─┐ outbound tunnel
                 │  ws://127.0.0.1:8777                    │  (Mac dials OUT)
                 ▼                                         ▼
            ┌──────────────── bridge daemon ────────────────┐
            │  rules engine (allow / approve / block)        │
            │  audit log (append-only JSONL)  ·  kill switch │
            └───────────────────────┬────────────────────────┘
                                    │ ws (localhost)
                                    ▼
                           Chrome extension (MV3)
                                    │
                                    ▼
                          your real, logged-in Chrome
```

- `extension/` - MV3 extension. `background.js` is the socket client + tab
  driver; `content.js` builds a trimmed interactive index and performs
  click / type / read inside the page.
- `host/bridge.mjs` - the daemon: ws server, command router, rules + audit.
- `host/rules.mjs` - the control layer: modes (`ask` / `follow_plan` /
  `autopilot`), domain allow/block lists, destructive-action gate, kill switch.
- `host/audit.mjs` - append-only JSONL of every verdict + result (→ `out/`).
- `host/cli.mjs` - terminal controller. `ba navigate|snapshot|click|type|read`.
- `test/mock-roundtrip.mjs` - E2E wiring test with a mock extension (no Chrome).

## Run it (local mode)

```bash
cd shared/browser-agent
npm install                 # brings in ws
npm run bridge              # starts the daemon on 127.0.0.1:8777
```

Then load the extension in Chrome: `chrome://extensions` → Developer mode →
**Load unpacked** → select `shared/browser-agent/extension`. It auto-connects
to the bridge.

Drive it from another terminal:

```bash
node host/cli.mjs policy mode=autopilot
node host/cli.mjs navigate https://example.com
node host/cli.mjs snapshot                 # lists clickable elements as e1, e2, ...
node host/cli.mjs click e3
node host/cli.mjs type e5 "hello" --submit
node host/cli.mjs pause                     # kill switch on
```

### Teach it a task, then run it fast (M3)

```bash
node host/cli.mjs record my-task           # start recording
# ... drive the task once (navigate / click / type) ...
node host/cli.mjs record-stop
node host/cli.mjs skills                    # list skills + their level (LEARN/RECORD/REPLAY/AUTOPILOT)
node host/cli.mjs replay my-task            # replay fast; promotes to REPLAY after 3 clean runs
```

A skill replays by stored selectors (no model in the loop). If the page drifts,
the content script re-finds the element by its accessible name and the new
selector is written back into the skill - it self-heals. A failed run demotes it
back to RECORD until it re-earns trust.

## Command cheat sheet

`node host/cli.mjs <verb> ...` (ground rule: look facts up in the terminal, use
the browser only for the action).

| Area | Verbs |
|---|---|
| Tabs/windows | `newtab <url>` `navigate <url>` `tabs` `use <tabId>` `where` `back` `forward` `stop` `reload` `close-tab [id] [--force]` `window new\|size\|max\|min` |
| Browser choice | `browsers` `use-browser <label\|brand\|auto>` `name-browser <label>` `dedicate [off]` (or click the icon) |
| See | `snapshot` `find <description>` `read [--offset N --limit M]` `tables [i]` `shot [--full\|--ref eN\|--labels]` `console` `network` |
| Wait/verify | `wait text\|gone\|sel\|sel-gone\|ref\|url\|idle <x>` `assert text <x>` `assert value <ref> <x>` |
| Act (trusted) | `mclick <ref\|x,y> [--double\|--right]` `hover` `drag <from> <to>` `scroll <dy>` `key cmd+a Enter` `insert <text>` `insert --secret <pw>` `dialog accept\|dismiss` |
| Forms | `fill-form "Label=value" ...` `check` `choose` `combo` `set` |
| Clipboard | `clip read\|write` `copy [ref]` `cut` `paste-clip` `paste` `select <ref>` |
| Sheets/Docs | `sheet goto\|write\|read\|clear\|format\|formula\|menu` `menu <path...>` `doc replace\|type` |
| Files | `download <url\|ref>` `save-image <ref>` `click-download <ref>` `upload <ref> <files>` `drop <target> <files>` `move-image` `pdf` |
| Login | `login` (Chrome's saved passwords) `session` `handoff "<msg>" [--until-url ...]` `handoff-done` |
| Watch me | right-click icon: Watch me / Stop watching, or `watch [name]` `watch-stop` - records what YOU do; passwords become `{{password}}` |
| Skills | `record <name>` `record-stop` `skills` `replay <name> [--param k=v] [--rows f.csv]` `skill-param` `skill-risk` |
| Oversight | `policy mode=ask\|follow_plan\|autopilot` `pause` `resume` `audit-shots on\|off` `npm run audit` - right-click icon: Take over / Give back |
| Extension | `reload-ext` (after editing extension files) |

## Choosing the browser

Click the Mattdaemon icon in the window the agent should use: the badge shows
**ON**, and from then on the agent only works in that window (its tabs go into a
green "Mattdaemon" tab group). Click again to release.

Running several browsers or profiles (Chrome, Brave, Edge, a work profile)?
Load the extension in each. `node host/cli.mjs browsers` lists them,
`name-browser "Work"` labels the current one, and `use-browser Work` (or a brand,
or `auto`) pins where commands go. Without a pin, commands follow the browser
where you last dedicated a window.

## Test

```bash
npm test                    # spawns bridge + mock extension, checks the wiring
```

## Roadmap

Tool-by-tool build plan (Tiers 0-8): see [TOOLS-ROADMAP.md](TOOLS-ROADMAP.md).

- **M1 (this)** - own extension + bridge, local mode, basic actions, rules
  scaffold, audit, kill switch, E2E wiring test. ✅
- **M2 (this)** - enforced approval gate (auto/deny/file/telegram), domain
  allow/block lists, dry-run mode, audit report via `term-link`. ✅
- **M3 (this)** - skill engine: record a task → replay by durable selectors →
  promote to fast after 3 clean runs → self-heal on page drift. ✅
- **M4 (this, SHIPPED OFF)** - outbound tunnel + VPS task runner: a task on the
  VPS drives this browser as you. Built and tested, but **disabled by default** -
  see "Going live" below. ✅ (mechanism), ⛔ (not activated)

## The VPS tunnel (M4)

```
VPS: node tunnel/vps-endpoint.mjs        # rendezvous + task queue (needs BA_TUNNEL_KEY)
Mac: node tunnel/agent-client.mjs        # dials OUT to the VPS; relays into the local bridge
VPS: node tunnel/task.mjs skill my-task  # enqueue a "my-browser" task
```

The Mac always dials out - the VPS never connects to the Mac, so no inbound port
is ever opened. Every relayed command still passes through the bridge's rules
engine (approval gate, allowlist, kill switch); the tunnel bypasses nothing.

### Running it over SSH

The endpoint can sit behind an SSH tunnel instead of a public address: run
`vps-endpoint.mjs` bound to 127.0.0.1 on the server, and let the Mac open an
outbound `ssh -L/-R` to it (`tunnel/mac-connect.sh <ssh-host>`). Closing the
tunnel removes all remote access at once. The key lives in `tunnel/config.json`
on both machines (gitignored, mode 600). Remote callers can do everything but
change the rules: no policy changes, no resume - only pause.

### Going live (deliberate, human-only step)

The agent client **refuses to start** unless all of these are set, so it can
never activate by accident:

- `BA_TUNNEL_ENABLED=1`
- `BA_TUNNEL_URL=wss://.../agent`
- `BA_TUNNEL_KEY=<long random device key>`  (your browser's remote-control password)

Copy `tunnel/config.example.json` → `config.json` (gitignored) to hold these.
Until you set them, running `npm run tunnel` just prints "DISABLED" and exits.

## Security note

M4 is remote control of your logged-in browser. It is built outbound-only (no
inbound port on your machine), behind the allowlist + approval gate + kill
switch, and will not be switched on without an explicit human checkpoint.
