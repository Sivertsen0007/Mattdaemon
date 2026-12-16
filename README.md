<div align="center">

# Mattdaemon

**Claude Code in a terminal that keeps running.**

A small, self-contained Mac app with tmux-backed terminal sessions that survive
closing the window - so you can come back to whatever Claude was doing. Served on
loopback only. Carries nobody's account.

![platform](https://img.shields.io/badge/platform-macOS%2013%2B-111827)
![engine](https://img.shields.io/badge/engine-Python%203%20%2B%20tmux-3776AB)
![shell](https://img.shields.io/badge/app-Swift%20%2F%20WKWebView-F05138)
![network](https://img.shields.io/badge/binds-127.0.0.1%20only-16a34a)
![release](https://img.shields.io/github/v/release/Sivertsen0007/Mattdaemon?color=111827)

</div>

---

## Contents

| | |
|---|---|
| **Start here** | [Install](#install) · [Updates](#updates) · [What it is](#what-it-is) · [Two ways to run it](#two-ways-to-run-it) · [First run](#first-run) |
| **How it works** | [Architecture](#architecture) · [The four pieces](#the-four-pieces) · [A keystroke's journey](#a-keystrokes-journey) · [Session state](#session-state-what-the-dots-mean) · [Status hooks](#the-hooks-that-make-the-dots-honest) |
| **Features** | [The window](#the-window) · [Copy and paste](#copy-and-paste) · [Handover: Mac to VPS](#handover-mac-to-vps) · [Handover: VPS to Mac](#handover-vps-to-mac) · [Agent collaboration](#agent-collaboration-agents-talking-to-each-other) · [Uploads](#uploads) |
| **Operating it** | [File access, once](#file-access-granted-once-not-every-week) · [Configuration](#configuration) · [Give it to someone else](#give-it-to-someone-else) |
| **Reference** | [HTTP API](#http-api) · [Constants](#constants-that-matter) · [Repository](#repository-and-git-setup) · [Testing](#testing) · [Troubleshooting](#troubleshooting) · [Design decisions](#design-decisions) |

---

## Install

Mattdaemon is a Mac app. Paste the blocks into Terminal, one at a time.

### Mac (Apple Silicon, macOS 13+)

```sh
# 1. What Mattdaemon drives: python3, tmux and Claude Code
xcode-select --install                     # python3 + git; skip if already installed
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"   # Homebrew; skip if you have it
brew install tmux
curl -fsSL https://claude.ai/install.sh | bash
```

```sh
# 2. The app itself, from the latest release, into ~/Applications
mkdir -p ~/Applications
curl -fL -o /tmp/Mattdaemon.zip \
  https://github.com/Sivertsen0007/Mattdaemon/releases/latest/download/Mattdaemon-macOS-arm64.zip
ditto -x -k /tmp/Mattdaemon.zip ~/Applications && rm /tmp/Mattdaemon.zip
xattr -dr com.apple.quarantine ~/Applications/Mattdaemon.app   # not notarised by Apple
```

```sh
# 3. Optional but recommended: the hooks that make the status dots accurate
git clone https://github.com/Sivertsen0007/Mattdaemon.git ~/Mattdaemon-src
bash ~/Mattdaemon-src/hooks/install.sh
```

```sh
# 4. Start it
open ~/Applications/Mattdaemon.app
```

The setup card asks for your own Claude Code login and the folder your sessions
should start in. Nothing of anyone else's comes with the app. From here on the app
updates itself (see [Updates](#updates)).

### Mac (Intel, or building it yourself)

The release is Apple Silicon only. On an Intel Mac, or to run your own changes,
build it (step 1 above first):

```sh
git clone https://github.com/Sivertsen0007/Mattdaemon.git ~/Mattdaemon-src
cd ~/Mattdaemon-src/macapp
./make-signing-cert.sh      # once per Mac, so macOS remembers its file access
./build.sh --install        # builds, signs, puts it in ~/Applications and starts it
bash ../hooks/install.sh
```

A copy you built yourself is signed with your own certificate, so it cannot verify
releases. Update it with `git pull` and `./build.sh --install` again.

### Updates

A Mac copy installed from a release keeps itself up to date. A few seconds after
it starts, and then once a day while it stays open, it asks GitHub for the latest
release. When there is a newer one, a box in the corner shows the version and
what is new, with **Update now**, **Later** and **Skip this version**. Update now
downloads the zip, checks it against the SHA-256 GitHub publishes, checks it is
signed by the same certificate as the copy you are running, then quits, swaps the
app and starts it again. Your sessions keep running through it, because they live
in tmux, not in the app. If the swap fails, the old app is put back.

The version label at the bottom of the sidebar opens **Settings > About &
updates**: your version, **Check for updates** (answers in a few seconds),
**Go back to v...** (the copy the last update replaced), and the state of the
status hooks, with **Update hooks** when the app carries newer ones. A skipped
version is offered again after a week. What changed in each release is in its
notes, for 0.4.0 in [RELEASE-NOTES-0.4.0.md](RELEASE-NOTES-0.4.0.md).

A copy built from source still shows the box, but tells you to update with
`git pull` instead.

### Cutting a release

The full checklist is [RELEASING.md](RELEASING.md). In short: the work happens
on a private branch, `scripts/export-public.sh` turns it into one squashed
commit on this repo's `main` (only the paths in `scripts/public-paths`, after a
secret scan and the test suite), and then, on the Mac that holds the
"Mattdaemon Local Signing" certificate, from a clean `main`:

```sh
./release.sh 0.4.0 --notes RELEASE-NOTES-0.4.0.md     # add --dry-run to try it
```

It runs the tests, builds and signs, checks the signature, zips to `dist/`,
commits and tags, creates the GitHub release as a draft, pushes the tag and
only then makes it public. It refuses a build not signed with that
certificate (every installed copy would refuse it), and refuses to run on the
private branch or in a tree that still holds a private path. The notes are
what people read in the update box, so write them for users.

### Bug reports

**Report bug**, top right in every window (pop-outs too), sends what the user
writes, plus the app and macOS version and connection timings. If they tick the
box, it also sends a screenshot, which they see before it goes. Nothing from a
session is added. Reports go to the bug desk at
`https://hub.mlmediahub.com/mattdaemon/bugs` (`bugdesk/bug_server.py`, service
`mattdaemon-bugs` on the VPS). The desk only accepts reports and never hands
them back, and it limits each sender to 10 an hour. If the desk is out of reach,
a report waits in the app's outbox and goes later.

Once a month, pull them down and read the new ones:

```sh
bugdesk/pull.sh          # copies into ~/Documents/Mattdaemon-bugs, lists what is new
bugdesk/pull.sh --all    # lists every report
```

---

## What it is

It is the same terminal as the AI-Hub dashboard at `:3333`, pointed at your own
machine and served on `127.0.0.1` only - nothing is exposed to the network.

Sessions are backed by **tmux**, so they outlive the window: close the app, reopen
it, and your shells, running processes and scrollback are still there. They do not
survive a reboot, because tmux does not.

**It carries nobody's account.** On first launch it asks for a Claude Code login
(your own subscription) and the folder your sessions should open in, and stores
both per user *outside* the app bundle - so the `.app` can be handed to someone
else as-is.

```
┌──────────────────────────────────────────────────────────────────────────┐
│  Mattdaemon                                                              │
├───────────────────┬──────────────────────────────────────────────────────┤
│ LOCAL          +  │  ┌────────────────────────┬───────────────────────┐  │
│  ● AI-Hub         │  │ ● AI-Hub               │ ● Whittle             │  │
│  ● Whittle        │  │                        │                       │  │
│  ● Morning        │  │  $ claude              │  $ npm run dev         │  │
│                   │  │  > building the thing  │  ready on :3000       │  │
│ VPS            +  │  │                        │                       │  │
│  ● CRM + Track    │  ├────────────────────────┴───────────────────────┤  │
│  ● Facebook ads   │  │ ● Morning                                      │  │
│  ● SEM            │  │  $ ...                                         │  │
│                   │  │                                                │  │
│ ▸ Saved (2)       │  └────────────────────────────────────────────────┘  │
│ ⚙                 │                                          [preview ▸] │
└───────────────────┴──────────────────────────────────────────────────────┘
     sidebar                        the wall (1-4 panes)
```

---

## Two ways to run it

```mermaid
flowchart LR
    A["git clone"] --> B{"Xcode<br/>command-line tools?"}
    B -->|yes| C["cd macapp<br/>./make-signing-cert.sh<br/>./build.sh"]
    C --> D["open build/Mattdaemon.app"]
    D --> E(["A real .app.<br/>Dock icon, folder picker,<br/>pop-out windows,<br/>native clipboard."])
    B -->|no| F["./run-terminal.sh"]
    F --> G(["Same engine, same UI,<br/>in your browser at<br/>127.0.0.1:8722"])

    style E fill:#16a34a,color:#fff,stroke:none
    style G fill:#2563eb,color:#fff,stroke:none
```

**Native app** - a real `.app` you double-click. Needs a one-off build on the Mac
(Swift toolchain / Xcode command-line tools).

```sh
cd macapp
./make-signing-cert.sh    # once per Mac - see "File access, granted once"
./build.sh
open build/Mattdaemon.app
# or: ./build.sh --install   -> puts it in ~/Applications, restarting a running copy
```

`build.sh` runs `swift build`, assembles `Mattdaemon.app`, bundles the Python engine
and `static/` into it, and codesigns it so Gatekeeper lets it launch. The result is
fully self-contained - move the `.app` anywhere and double-click it.

**No build** - no Xcode, no compilation. Good enough for daily use.

```sh
./run-terminal.sh
```

Starts `python3 server.py --port 8722` in the background, waits until it answers,
then opens that URL in your browser. `Ctrl-C` stops it; the script traps the exit
and shuts down the server it started.

Requirements either way: `python3`, `tmux`, `curl` on your `PATH`
(`brew install tmux` if you have not got it).

---

## Architecture

Everything is one process tree on your Mac, plus an optional read/write proxy to a
remote dashboard. No daemon you did not start, no service in the cloud.

```mermaid
flowchart TB
    subgraph mac["🖥️  Your Mac"]
        direction TB
        subgraph app["Mattdaemon.app  ·  Swift"]
            AD["AppDelegate.swift · 529 lines<br/>window · menu · child process"]
            WV["WKWebView<br/>loads 127.0.0.1:8722"]
            BR{{"bridge: messageHandlers.mts<br/>pickFolder · popOut · copy"}}
            AD --- WV
            WV -.-> BR
            BR -.-> AD
        end

        subgraph engine["Python engine  ·  bundled in Contents/Resources"]
            SRV["server.py · 2137 lines<br/>loopback HTTP · SSE · routing"]
            TM["terminal_manager.py · 1194 lines<br/>tmux · state · streams"]
            SET["setup.py · 436 lines<br/>first run · per-user config"]
            SRV --> TM
            SRV --> SET
        end

        subgraph tmuxsrv["tmux server  ·  socket 'mlsterm'"]
            S1["session<br/>claude"]
            S2["session<br/>shell"]
            S3["session<br/>claude"]
        end

        WV -->|"HTTP + SSE<br/>127.0.0.1:8722"| SRV
        TM --> tmuxsrv
        SET -.->|reads/writes| CFG[("~/Library/Application Support/<br/>MLSuiteTerminal/mts-config.json<br/>mode 0600")]
    end

    subgraph box["☁️  Optional: an AI-Hub dashboard"]
        VPS["dashboard :3333<br/>its own tmux sessions"]
    end

    SRV <-->|"Bearer token,<br/>server-side only"| VPS

    style app fill:#fef3c7,stroke:#f59e0b
    style engine fill:#dbeafe,stroke:#3b82f6
    style tmuxsrv fill:#dcfce7,stroke:#22c55e
    style box fill:#f3e8ff,stroke:#a855f7
    style CFG fill:#fff,stroke:#6b7280
```

**The token never reaches the browser.** VPS calls are proxied by `server.py`, which
holds the token; the page only ever talks to `127.0.0.1`.

### The four pieces

| File | Lines | Owns |
|---|---:|---|
| [`server.py`](server.py) | 2137 | The loopback HTTP server, SSE streams, the setup API, the VPS proxy and poller, and both handover directions. |
| [`terminal_manager.py`](terminal_manager.py) | 1194 | Everything tmux: creating, listing, writing to, resizing and killing sessions; reading pane output; and deciding what state a session is in. |
| [`setup.py`](setup.py) | 436 | First-run state, requirement checks, folder validation, and the per-user config file. |
| [`static/index.html`](static/index.html) | 3005 | The whole front end - xterm.js, the session wall, sidebar, settings, setup card. One file, no build step. |
| [`macapp/`](macapp/) | 555 | The Swift shell: a window, a `WKWebView`, the menu bar, the bridge, and `build.sh` / `make-signing-cert.sh`. |

Sessions live in a **dedicated tmux server** on socket `mlsterm`, isolated from any
other tmux you run. Scrollback is kept at 50 000 lines per session.

---

## A keystroke's journey

Two things here are not obvious, and both were bugs first.

```mermaid
sequenceDiagram
    autonumber
    participant U as You
    participant X as xterm.js
    participant Q as input queue
    participant S as server.py
    participant T as tmux
    participant C as claude

    U->>X: press a key
    X->>Q: one character
    Note over Q: Leading edge: the FIRST key goes<br/>out alone, immediately. Only what<br/>arrives while that request is in<br/>flight is batched into the next.
    Q->>S: POST /api/terminal/input
    S->>T: send-keys
    T->>C: stdin
    C-->>T: output
    T-->>S: pane read
    S-->>X: SSE event (tagged with sid)
    X-->>U: painted
```

**Why the leading edge matters.** It used to wait 16 ms and send whatever had piled
up, which merged ordinary typing into multi-character writes. Claude Code reads a
multi-character chunk as a **paste**, and several keys only work as keystrokes: `!`
opens bash mode only as a single press into an empty prompt; in a paste it is just
an exclamation mark. A batched Enter becomes a line break instead of submitting.

**Solo keys** never share a write with anything else, for the same reason:

```
\r   \n   Esc   Ctrl-C   Ctrl-D   Tab
```

Escape merged with the next character is worse still - together they form an escape
sequence that means something else entirely.

**One connection for the whole wall.** `GET /api/terminal/stream-multi?sids=a,b,c`
streams several sessions down a single SSE connection, each event tagged with the
session that produced it. A browser allows about six connections per origin; a pane
each would have starved everything else the page needs to do.

---

## Session state: what the dots mean

The dot next to each session is not decoration - it is a real classification, and
getting it wrong cost real hours before it was fixed.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> idle
    idle --> working: esc-to-interrupt appears
    working --> idle: back at the prompt
    working --> attention: permission or y-n prompt
    attention --> working: you answer
    attention --> idle: you answer
    idle --> looping: a loop is running
    looping --> idle: loop ends
    idle --> offline: pane gone
    working --> offline: pane gone
    offline --> [*]
```

| Dot | State | Means |
|:---:|---|---|
| 🟢 | `idle` | Back at the prompt, waiting for you. **Even if a background agent is still churning** - the dot tracks the main loop only. |
| 🟡 | `working` / `looping` | Actively working: `esc to interrupt` is on screen, a hook stamp under 90 s old, or a real subprocess is alive. |
| 🔴 | `attention` | Wants an answer - a permission box or `(y/n)` in the **live region at the bottom of the pane**, or a Notification hook. |
| ⚫ | `offline` | The pane is gone. |

Two lessons are baked into that logic:

- **Only the bottom of the pane counts.** Matching the whole visible screen meant an
  *already answered* permission box, or any transcript text containing `(y/n)`, kept
  the dot red long after the session had moved on.
- **Hook stamps expire.** `Stop` does not fire when you interrupt Claude with Esc, so
  a `working` stamp could stick for ever. A stamp older than **90 s** is ignored, and
  the pane-text and process heuristics are the floor underneath it.

### The hooks that make the dots honest

Two of those inputs are not in the app at all - they are Claude Code hooks, and
without them the dots fall back to screen-scraping and are wrong in exactly the
cases they exist for. A fresh Mac needs them installed, which is one command:

```bash
./hooks/install.sh
```

| Hook | Stamps | Why the pane alone cannot tell you |
|---|---|---|
| `hooks/webterm-state.sh` | `@webstate` | A session that has stopped and one waiting on a permission box can look identical on screen. |
| `hooks/webloop-stamp.py` | `@webloop` | A `/loop` between iterations sits at a prompt looking finished. The stamp carries the loop's own next-tick deadline, so a dead loop goes honestly green. |

`webterm-state.sh` also stamps **`@webneed`** - *why* a red session wants you, as
`kind|epoch|headline`. The rail shows the kind as a chip on the row and the
sentence as its tooltip, so a plan awaiting your go-ahead is distinguishable
from a Bash permission without opening the session:

| Kind | Stamped on | Headline |
|---|---|---|
| `plan` | `PreToolUse` with `ExitPlanMode` | "plan ready for your go-ahead" |
| `approval` | `PermissionRequest` | the Bash command, or the file being edited |
| `question` | `PreToolUse` with `AskUserQuestion`, or a Notification | the question itself |

This is the one thing a pane scrape genuinely cannot answer: a plan and a
permission draw nearly the same box, and the only text available to scrape is
whatever happened to sit above the options. The hook is handed the tool name and
its input at the moment the turn stopped, so it knows. `_pane_reason` in
`terminal_manager.py` stays underneath as the floor, for a session that was
already waiting before the hook was installed and for an agent that fires no
hooks at all. The stamp is cleared by `Stop`, `PostToolUse` and any ordinary
`PreToolUse`, so an answered box leaves nothing behind, and `all_states` only
answers for sessions the dots already call `attention` - a stale stamp can never
turn a green row red.

The script copies both into `~/.claude/hooks/`, wires them into the eight events
`settings.json` needs, and is safe to re-run: it backs the file up, adds only
what is missing, and leaves your own hooks and settings alone. Restart your
Claude Code sessions afterwards. The VPS has its own copy of the state hook
(`aihub-web` socket scope, and it owns Telegram pushes); these are the Mac half.

The app carries these hooks too (`Contents/Resources/hooks/`, with a manifest of
their hashes and every older version from git). An in-app update swaps only the
app, so the engine compares `~/.claude` with what it carries on start and in
**Settings > About & updates**: up to date, out of date, not installed, or
changed by you. When they are out of date the version label gets its small dot
and Settings offers **Update hooks**: one click backs up the two scripts and
`settings.json` under `~/Library/Application Support/MLSuiteTerminal/hook-backups/<time>/`,
then runs the same install as `hooks/install.sh` (both are `hooks/hookinstall.py`).
A hook you changed yourself is never replaced without a second, explicit yes.
Nothing is ever updated silently.

---

## The window

- **Session wall** - 1 to 4 panes in a grid, manual ordering, and a *Saved for later*
  folder for sessions you want to keep but not look at. Each layout looks like its
  icon in the picker: three panes is one big one on the left at full height with the
  other two stacked beside it, not three of a size.
- **Changing the layout changes only the layout.** Go from two panes to three and the
  two you were looking at stay exactly where they are; the new pane waits, empty,
  until you put something in it. It used to fill itself with the next unused session,
  which both added one you had not asked for and left you to undo it if you wanted a
  different one there. Narrowing keeps what it hides, so going back up finds the wall
  as you left it.
- **A sidebar you can size or hide.** Drag the sidebar's right edge to make it wider
  (up to half the window) or narrower (down to 200 px), and the terminals take the
  space. Drag it past the narrow end, or double-click the edge, and it folds away
  completely; the ▤ button at the left of the terminal header, or ⌘\, brings it
  back. The width and whether it is hidden survive a reload. Focus mode keeps its
  own rule: the list is hidden there, and its ▤ button shows it for the moment.
- **Pop-out windows** - drag a session out and it gets a real window, which can live
  on a second monitor. Same page, same server, `?solo=<sid>` - no second terminal
  implementation to keep in step. The shell is a tmux session and outlives any window
  onto it, so closing one is not closing the session; the grid takes it back.
- **What a session builds opens in your browser.** A visual plan from `/farm`, a
  file shown with `term-show`, a URL printed in the output and clicked: all of it
  is handed to your default browser, including a plan a VPS session wrote. There
  is no web view inside the app, on purpose - an iframe cannot show half the web
  (`x-frame-options` makes a panel that is permanently blank), a plan is a
  full-width document, and a browser tab can be scrolled, kept, printed and
  shared while you carry on in the terminal.
- **The plan button** reopens the latest one for the focused session, for when you
  have closed the tab. It is hidden until that session has made something.
- **Right-click a session** - rename, save for later, close, and whichever handover
  direction applies.
- **One agent, several sessions.** Right-click an agent in the Agents panel and pick
  **Open another on the VPS** (or **on this Mac**) to start one more session of it
  next to the one already running there, for a second task in parallel. Each is its
  own tmux session, numbered on its machine (*Shop API*, then *Shop API 2*, *Shop API
  3*; a closed one's number is used again), and listed as its own row under the
  agent's row, VPS first, then this Mac. Closing one leaves the others running.
- **Name an agent's sessions.** Double-click (or right-click > Rename) one of the
  session rows under an agent to give it a name of its own, say *local*, *VPS* or
  *testing*. Only that row (and the agent's menu) shows it: the session keeps its own
  name, so it stays the agent's. Clear the name to go back to the agent's. Names are
  kept in this app, per session, like folders.
- **Survives sleep.** A Mac waking up leaves a TCP connection that is gone without
  either end being told. The SSE relay times out after 45 s (three missed 15 s pings)
  and the front end reconnects, instead of staring at a frozen terminal.

---

## Copy and paste

**Marking text copies it.** Drag across anything in a terminal and it is on the
clipboard when you let go - no second action, ⌘V works straight away. ⌘C does the
same for a selection, and is left alone when there is none, so it stays the interrupt
the shell expects.

Worth knowing why this needed writing at all:

> xterm keeps its **own selection model**. The highlighted text is not a DOM
> selection, so WebKit's own Copy - the Edit menu item, and therefore ⌘C - found
> nothing to copy and quietly left the clipboard holding whatever was in it before.
> "It says Copied and copies nothing" was not a clipboard bug. The copy never
> happened, and nothing said so.

```mermaid
flowchart TD
    A["mouseup with a selection<br/>or Cmd+C"] --> B{"native bridge?<br/>webkit.messageHandlers.mts"}
    B -->|"in the .app"| C["postMessage cmd:copy"]
    C --> D["NSPasteboard.setString"]
    D --> OK

    B -->|"in a browser"| E{"navigator.clipboard?"}
    E -->|yes| F["writeText"]
    F -->|resolved| OK
    F -->|rejected| G

    E -->|no| G["hidden textarea + execCommand<br/>focus saved and restored"]
    G -->|true| OK["✅ toast: Copied N characters"]
    G -->|false| NO["❌ toast: the browser blocked it"]

    style OK fill:#16a34a,color:#fff,stroke:none
    style NO fill:#dc2626,color:#fff,stroke:none
    style D fill:#fef3c7
```

Three routes, best first, and it only says *Copied* when one of them actually
succeeded:

1. **The native bridge → `NSPasteboard`.** No user-gesture rule, no secure-context
   rule, and it cannot half-succeed. The `.app`'s path.
2. **`navigator.clipboard`** for a plain browser. `127.0.0.1` is a secure context, so
   it is available - but it wants a live user gesture, which is why the copy happens
   *inside* the `mouseup`, not on a timer that would have dropped it.
3. **A hidden textarea + `execCommand`**, with focus captured and put back (or the
   terminal stops taking keystrokes the moment you copy out of it). Focus-flaky,
   hence last.

Pasting in is unchanged: ⌘V types into the shell, and a pasted screenshot is uploaded
into the session instead.

---

## Handover: Mac to VPS

Right-click a **local** session → **Send to VPS**.

A running process cannot be moved between machines - its memory, file descriptors and
tty are Mac-local - so this is a *handoff*, not a migration.

```mermaid
sequenceDiagram
    autonumber
    participant You
    participant M as Mattdaemon
    participant LC as local Claude
    participant B as the box :3333
    participant RC as new Claude there

    You->>M: right-click → Send to VPS
    M->>M: map folder via vps.path_map
    alt no mapping for this folder
        M-->>You: ❌ refused, rather than dropped somewhere unrelated
    end
    M->>M: git status in that folder
    alt working tree is dirty
        M-->>You: ⚠️ "the box has its own clone" - confirm?
        You->>M: send anyway
    end
    M->>LC: type the brief request, then Enter separately
    Note over LC: writes /tmp/mts-handoff-SID.md
    M->>M: poll until the file stops growing
    M->>B: POST /api/terminal/start
    M->>B: quoted heredoc → the brief lands byte-identical
    M->>B: read the brief, delete it, then run claude on it
    B->>RC: opens on the brief
    M-->>You: switched to the new VPS pane
    Note over LC: 🟢 the local session keeps running.<br/>Nothing closes it.
```

The brief travels through a **quoted heredoc**, so the shell performs no expansion at
all and prose containing `$`, backticks or quotes arrives intact. A line equal to the
delimiter would end it early, so those are defanged first.

A session running a plain shell has no conversation to hand over, so it is simply
reopened in the mapped folder.

---

## Handover: VPS to Mac

Right-click a **VPS** session → **Bring to Mac**. The mirror of the above, with the
part the outbound direction does not need: **the files.**

Going out, the box already has its own clone and only needs to know what to do.
Coming back, this Mac is behind by whatever the box has been building, so a brief on
its own would describe files that are not here.

```mermaid
sequenceDiagram
    autonumber
    participant You
    participant M as Mattdaemon
    participant B as the box :3333
    participant RC as Claude there
    participant G as git
    participant LC as new local Claude

    You->>M: right-click → Bring to Mac
    M->>B: GET /api/terminal/diff?sid=… (where is it?)
    M->>M: map that path back to this Mac
    M->>G: git status here
    alt local tree is dirty
        M-->>You: ⚠️ "it will fetch but not merge" - confirm?
        Note over M: asked BEFORE the box is bothered,<br/>so no handover is spent on a cancel
    end
    M->>RC: "commit and push, then write the brief"
    Note over RC: 1. commit + push<br/>2. write brief behind a header:<br/>CWD / BRANCH / COMMIT / PUSHED
    RC->>B: brief lands in the repo .git/mts-handoff-ID.md
    M->>B: GET /api/terminal/file?path=… (poll until stable)
    M->>M: parse the header
    loop up to 120 s
        M->>G: git fetch --all --prune
        M->>G: is COMMIT here yet?
    end
    M->>G: git merge --ff-only  (only if clean + same branch)
    M->>M: start local session named NAME (VPS handover)
    M->>LC: claude "$BRIEF"  (prefixed with where it came from + what git did)
    M-->>You: switched to the new local pane
    Note over RC: 🟢 the VPS session keeps running.
```

### Git is deliberately two separate steps

| Local state | Fetch | Merge | Why |
|---|:---:|:---:|---|
| Clean, same branch | ✅ | ✅ fast-forward | Nothing of yours to lose. |
| Uncommitted changes | ✅ | ❌ | You have work here. Moving your HEAD under you is help nobody asked for. |
| On a different branch | ✅ | ❌ | The work belongs on its own branch; switching for you is a decision, not a convenience. |
| Would not fast-forward | ✅ | ❌ | Diverged. Reported in plain words. |
| Commit never arrived (120 s) | ✅ | ❌ | The box probably could not push. Said so, rather than silently opening on files that are not here. |

Fetching is always safe and is what actually moves the work, so it happens whatever
state the tree is in. The result - whichever row you landed on - is written into the
opening prompt, so the local Claude knows exactly what it is working with.

### Where the brief lives

The brief is read back through the box's **own file endpoint**, so no shell is needed
on the far side (Claude owns that prompt - there is nothing to type an `rm` into). It
is written to `<repo>/.git/mts-handoff-<id>.md`: inside the folder that endpoint
serves, and somewhere git itself never looks, so a handover never leaves a stray file
in the working tree.

The files do stay there afterwards. To clear them:

```sh
find . -name 'mts-handoff-*.md' -path '*/.git/*' -delete
```

### Folder mapping

One mapping, read in both directions, so a session sent out and brought back lands in
the folder it started in. **Settings → VPS → Folder mapping**, one `local = remote`
per line. Longest match wins; subfolders follow. There is no built-in default: one
machine's folder layout is nobody else's.

```
~/Documents/AI-Hub  =  /home/aihub/AI-Hub
~/Documents/mlsuite =  /home/aihub/mlsuite
```

---

## Agent collaboration: agents talking to each other

Agents from one connection (Settings > Agents) can talk to each other while they
work, each in its own session, on this Mac or the VPS. **The agents start the
conversation themselves**, with their own room tool (one says something to
another, invites a third, or asks for a partner); you never open a room in
Mattdaemon. Mattdaemon does not know what a room is either: your tool does. A
connection opts in with a `collab` block that names the commands Mattdaemon runs
to watch the rooms (plus one way to read a room's thread):

```jsonc
"collab": {
  // prints every open room as JSON (shape below)
  "statusCommand": "my-rooms status --json",
  // closes one; stdin: {"room": "<id>", "summary": "..."}  (optional: without it
  // the app cannot close a conversation, the agents still can)
  "closeCommand":  "my-rooms close --stdin-json",
  // the thread, one JSON message per line: either a command (stdin: {"room": "<id>"})...
  "readCommand":   "my-rooms cat --stdin-json",
  // ...or where the file is, on "local" or "vps" (read through the box's /api/terminal/file)
  "roomFile":      "/srv/rooms/{room}.jsonl",
  "roomFileHost":  "vps"
}
```

An `openCommand` from an older block is still accepted and ignored.

- **No value is ever part of a command line.** The commands take no placeholders
  (Settings refuses any `{name}` in them); the room and the summary you type go to
  the command's **stdin** as one JSON object on one line, UTF-8, at most 64 KB, and
  are never logged. So a summary full of quotes, `$(...)`, backticks or `;` cannot
  run anything, here or on another machine, however the command is written.
- **Through ssh**, stdin passes unchanged, so a tool on the box is simply
  `ssh -o BatchMode=yes box 'cd /srv/tool && my-rooms close --stdin-json'`. The
  command line is your own fixed text, so quote it however you like. The far side
  runs it with your **login shell there, which must be POSIX** (sh, bash, zsh,
  dash); the same goes for the box sessions Mattdaemon types its own lines into.
- The only placeholder anywhere is `{room}` in `roomFile`: a room id, which must
  match `[a-z0-9-]{6,40}` exactly, in a path, never in a shell.
- The commands run on this Mac, in the connection's folder, with a time limit.

**Status JSON** (what `statusCommand` prints):

```json
{"rooms": [{"id": "c-20261204-ab12", "client": "acme", "goal": "...", "card": null,
            "status": "open", "last_n": 7, "opened_by": "website@box",
            "members": [{"agent": "website", "where": "box", "unread": 0,
                         "session": "tmux:web-3f2a9c", "invited": false},
                        {"agent": "tracking", "where": null, "unread": 2,
                         "session": null, "invited": true}],
            "asks": [{"n": 6, "from": "website@box", "agent": "tracking", "on": "mac",
                      "brief": "...", "at": 1764835200}]}]}
```

`where`/`on` is `mac` or `box`; an invited member that has not joined yet has
`where: null` (its machine is not known). A member's `session` is where its room
tool last ran (see Nudges; it matches `[A-Za-z0-9][A-Za-z0-9:._@/+-]{0,119}`, anything
else is treated as not given) and `invited` is true until it has joined; an older
tool that sends neither still works (no session known, joined). A thread line is
`{"n", "at", "from": "<agent>@<mac|box>" | "system", "kind": "say"|"join"|"leave"|"invite"|"ask-partner"|"close", "text", "ask"?}`;
the popover shows `join`, `leave` and `invite` as quiet system lines.

**What you see.** Rooms come only from the status command: it runs every 10 s
while a connection has an open room and every 30 s while it has none - one run at
a time, with a time limit, backing off (20, 40, ... up to 120 s) while it fails,
for example when the box is unreachable. While an agent is in an open room its row
in the Agents panel says **talking with Beta (box)** (or with several). Click that
line for a small read-only popover with the thread: sender (with `@mac`/`@box`),
time and text, always as text, never as HTML. **Close conversation** there asks
for a one-line summary and runs `closeCommand` with it. Rooms the status command
no longer reports are gone from the app.

**Which session a member is.** Every session Mattdaemon starts gets
`MATTDAEMON_SESSION=<its id>` in its environment (an agent started from its row,
and every Mac session; a box session started from the box's own page has none), and
the room tool records it on the member as `session`; outside one it records
`tmux:<tmux session name>`. Mattdaemon maps it back: a Mattdaemon id as it is,
`tmux:web-<id>` on the box to that box session, `tmux:<name>` on this Mac to the
session with that tmux name. When the member gives none, or names one that is not
running, or names a session that is not this agent's own (another agent's row),
it falls back to the agent's **one** running session on that machine
(on either machine for an invited member whose machine is not known yet). With
two it never guesses: that member is not nudged.

**Nudges.** When a member's session is **idle** (its dot is green) and the status
says it has unread messages, Mattdaemon types one line naming the latest sender
(read off the thread) and how to answer it, so the agent answers its colleague
rather than you:

```
Mattdaemon: alpha wrote to you - read it with collab.py read and answer with collab.py say alpha '...'
```

When the sender is not known, or its id is not a plain agent id
(`[a-z0-9][a-z0-9_-]{0,40}`), the line is

```
Mattdaemon: new message in your collab room - read it with collab.py read
```

Then Enter, once per new batch of messages (it remembers the room's last message
number it nudged for). It never types anything else into a session, and never the
room's own text. It never types over a draft either: the member's screen must show
Claude's input box with nothing typed in it (a dim placeholder hint, with or without
the cursor on it, counts as empty; a letter under the cursor with no dim hint in the
box is typing), or the nudge waits for a later poll - the Enter
would otherwise send the draft. The box is read again after the line goes in, and
the Enter is sent only if it holds that line and nothing else, so text you type at
that moment is never submitted; if you typed in front of the line, the line is
taken back out exactly. A member whose pane is back at a plain shell (its agent
ended) is never nudged.

On this Mac the engine reads the pane itself. **A box pane is read by the page**,
because the box has no route that hands out a pane's text: for every box member a
nudge is due for, the page keeps that session on its output stream - the pane on
screen when there is one, otherwise a hidden pane made just for this (never
mounted, drawn larger than any real window so the box's screen is not wrapped,
and reporting no size, so it cannot shrink the box's window). It reads the input
box there, asks the engine for the line, then reads it again against exactly the
line the engine typed: every 0.4 s for up to 10 s while the box shows nothing yet
or only the start of the line (a box a round trip or two away), the Enter as soon as
it shows the whole line, the take-back if other text came in front of it, and never
an Enter on a guess.
The hidden pane goes once the nudge is done. So a box member is nudged whether or
not its pane is on screen, as long as the Mattdaemon window is open.

**Notices.** A member with unread messages and **no** running session on its
machine shows a notice "**Alpha wrote to Beta**" with **Open**. For an invited
member whose machine is not known yet the notice offers **Open on the box** (first
while the box is online) and **Open on the Mac**, so you pick (with the setting below on, it starts on the box
when it can run there and the box is online, else here). A pending ask for a
partner is a notice too ("Alpha asks for Gamma on the box", with the brief). Only
your click starts the agent (unless you turn the setting below on): on that machine, in
the room (`MATTDAEMON_ROOM=<room id>` exported in front of the connection's Start
with line, together with `MATTDAEMON_SESSION`), and for an ask with the brief
written to a file the same safe way as a handover brief (an `0600` file on this
Mac; base64 typed with history off on the box), whose path is passed as
`MATTDAEMON_BRIEF`. The brief's text is never typed. The launched command should
read that file (and may delete it); Mattdaemon deletes it 10 minutes after the
start in any case (on the box a `nohup` reaper started with the session; on this
Mac its own sweep, and at once when the last room closes), and a box write that
fails half way removes its pieces. A notice is opened once: a second click finds it
handled, and an opened ask does not come back. Settings > Agents > Agent
collaboration has **Open partner sessions automatically**, off by default; with it
on, a start that fails is tried at most 3 times, 30 and 60 s apart, and a notice
that got a session (even one that could not be set up) never gets a second.

The thread is read only when the room has moved on, at most every 30 s while no
status is known, and a room whose thread cannot be read waits 8, 16, ... up to
120 s between tries. What this Mac remembers about a room (the batches it nudged
for, the notices it handled) is kept in `collab-rooms.json` next to the config file.

### Browser bridge

Agents that drive a browser often go through a small local bridge (a WebSocket
server a browser extension connects to). Settings > Agents > Browser bridge can
show its status as a dot in the Agents panel - a TCP connect to its address, by
default `ws://127.0.0.1:8777`, nothing is sent - and, if you give it a start
command and tick **Keep it running**, start it when nothing listens (at app start
and whenever it dies), never more than once every 30 s. All of it is off by
default. Its output goes to `Mattdaemon/browser-bridge.log` in the app's log folder
(`~/Library/Logs`): the folder is made `0700` and the file is never opened through a
symlink.

---

## Uploads

Paste a screenshot, drop a file from Finder, or press **Attach**: the bytes go to the
session's `.uploads` directory and the returned path is typed into the prompt, so
Claude can read a file that only exists on your Mac. Limit 5 MB. A plain-text paste
falls through to the shell as normal.

---

## File access, granted once, not every week

macOS asks an app before it may read your Documents, Desktop or Downloads. That is
fine once. It was happening again and again for a reason worth knowing.

```mermaid
flowchart LR
    subgraph before["❌ Ad-hoc signed  ·  codesign -s -"]
        direction TB
        A1["build #1"] --> A2["designated =><br/>cdhash H'4f5962…'"]
        A2 --> A3["you grant Documents ✅"]
        A3 --> A4["rebuild"]
        A4 --> A5["designated =><br/>cdhash H'9b31c7…'"]
        A5 --> A6["🔁 a different app.<br/>Grant thrown away.<br/>Ask again."]
    end

    subgraph after["✅ Signed with a stable identity"]
        direction TB
        B1["build #1..#99"] --> B2["designated =><br/>identifier 'com.…mlsuiteterminal'<br/>and certificate leaf H'c5d887…'"]
        B2 --> B3["you grant Full Disk Access ✅"]
        B3 --> B4["rebuild, and rebuild, and rebuild"]
        B4 --> B5["🎯 same identity.<br/>Grant kept."]
    end

    %% Invisible link. With nothing joining them the two subgraphs have no order
    %% to lay out by, and mermaid stacks them with "after" on top - which reads
    %% the comparison backwards. This puts before on the left, after on the right.
    A1 ~~~ B1

    style before fill:#fee2e2,stroke:#dc2626
    style after fill:#dcfce7,stroke:#16a34a
    style A6 fill:#dc2626,color:#fff,stroke:none
    style B5 fill:#16a34a,color:#fff,stroke:none
```

An **ad-hoc signed** app - which is what a locally built app gets by default - has no
signing identity, so the only thing macOS can identify it by is the hash of the binary
itself. Rebuild it and that hash changes, so as far as the privacy system is
concerned this is a different app that happens to have the same name and icon, and
every permission you granted the last one is gone.

**The fix, once per Mac:**

```sh
./macapp/make-signing-cert.sh     # creates a self-signed code-signing certificate
./macapp/build.sh                 # picks it up automatically from then on
```

Then grant it properly, once:

> **System Settings → Privacy & Security → Full Disk Access → + → Mattdaemon**

Full Disk Access rather than folder-by-folder, because this is a terminal: the
sessions in it run Claude Code against whatever project you open, and answering a
dialog per folder for the rest of time is the thing you are trying to stop. It is the
same grant people give Terminal.app and iTerm, for the same reason.

Two things worth knowing:

- **The certificate is self-signed and local.** Not a Developer ID; it does not
  notarise anything and does not make the app distributable. It makes *your* builds
  keep *your* permissions. Someone who clones this repo and builds without running
  the script still gets a working ad-hoc build - it just forgets.
- **tmux outlives the app.** A tmux server started by an *older* copy does not inherit
  the new grant. If prompts survive the change, that server is why: quit the app,
  `tmux -L mlsterm kill-server` (this ends your local sessions), and reopen. Adding
  `~/.local/bin/tmux` to Full Disk Access closes the same gap without losing anything.

---

## First run

The first launch shows a setup card instead of the terminal. Nothing can open a shell
until it is done - **the server refuses, not just the page.**

```mermaid
flowchart TD
    START(["launch"]) --> Q{"setupComplete<br/>in the config?"}
    Q -->|yes| APP(["the terminal"])
    Q -->|no| S1

    S1["1 · Requirements<br/>looks for Claude Code and tmux,<br/>shows the install command<br/>for whichever is missing"] --> S2
    S2["2 · Your folder<br/>native picker in the app,<br/>folder list in a browser"] --> V{"does it exist?"}
    V -->|no| S2
    V -->|yes| S3["3 · Sign in to Claude<br/>runs claude auth login --claudeai<br/>in a real terminal inside the card"]
    S3 --> W{"Claude Code reports<br/>itself signed in?"}
    W -->|no| S3
    W -->|yes| DONE["setupComplete written<br/>the sign-in session is kept<br/>and renamed after your folder"]
    DONE --> APP

    style APP fill:#16a34a,color:#fff,stroke:none
    style DONE fill:#dcfce7
```

**The app never sees a password or a token.** Step 3 is the same flow as signing in
from Terminal.app: it types the command, the browser handshake happens between Claude
Code and Anthropic, and this server only asks Claude Code *who is signed in*.

Afterwards all three live behind the gear in the sidebar, along with the optional VPS.
Signing in as someone else, changing folder, or re-running the whole setup are all
there.

---

## Configuration

```
~/Library/Application Support/MLSuiteTerminal/mts-config.json
```

Per user, outside the app bundle, `0600` because it can hold a VPS token. **The app
writes it; you never have to.** A `mts-config.json` next to `server.py` is read as a
fallback for a source checkout, and never written.

```jsonc
{
  "setupComplete": true,
  "home": "~/Documents/my-project",   // where new sessions open
  "port": 8722,

  // Optional, off by default.
  "vps": {
    "base_url": "http://203.0.113.10:3333",
    "token": "PUT_DASHBOARD_TOKEN_HERE",
    "path_map": {
      "~/Documents/my-project": "/home/you/my-project"
    }
  }
}
```

Until someone connects a VPS there is no VPS section and no mention of it outside
Settings: **a fresh install is a purely local terminal.**

Changing the working folder applies to sessions you open from then on; the ones
already running stay where they are, because a running shell cannot be moved.

---

## HTTP API

Everything the page can do, it does over this. All of it is loopback-only; a `vps:`
prefix on a session id routes the same call through the proxy to the box instead.

### Terminal

| Method | Path | Does |
|---|---|---|
| `GET` | `/api/terminal/sessions` | List sessions, local and (namespaced `vps:`) remote. |
| `GET` | `/api/terminal/states` | The dot for every session. |
| `GET` | `/api/terminal/stream?sid=` | SSE output for one session. |
| `GET` | `/api/terminal/stream-multi?sids=a,b,c` | SSE for several, each event tagged with its `sid`. |
| `GET` | `/api/terminal/file?path=` | Serve a file a session produced (restricted to the working folder). |
| `GET` | `/api/terminal/plan?path=` | Serve a visual-plan HTML to the browser (`plans/*.html`). |
| `GET` | `/api/terminal/health` | Timing counters - how the app is behaving, in numbers. |
| `POST` | `/api/terminal/start` | New session. |
| `POST` | `/api/terminal/input` | Write to a session. |
| `POST` | `/api/terminal/resize` | Resize a pane. |
| `POST` | `/api/terminal/rename` | Rename. |
| `POST` | `/api/terminal/stop` | Kill a session - **the only path that destroys a shell.** |
| `POST` | `/api/terminal/upload` | Base64 file into the session's `.uploads` (5 MB cap). |
| `POST` | `/api/terminal/send-to-vps` | Mac → VPS handover. |
| `POST` | `/api/terminal/bring-from-vps` | VPS → Mac handover. |

### Agent collaboration

| Method | Path | Does |
|---|---|---|
| `GET` | `/api/collab/rooms` | The open rooms the status commands report, with members, notices, box nudges due and settings. |
| `GET` | `/api/collab/thread?room=&after=` | A room's messages after number `after`. |
| `GET` | `/api/collab/bridge` | The browser bridge's state. |
| `POST` | `/api/collab/close` | `{room, summary}` - run closeCommand. |
| `POST` | `/api/collab/wake` | `{room, agent, where}` - start a member that has news and no session, in the room, once. |
| `POST` | `/api/collab/ask/open` | `{room, n}` - start the partner an ask names, once. |
| `POST` | `/api/collab/ask/dismiss` | `{room, n}` - mark an ask handled without starting anyone. |
| `POST` | `/api/collab/nudge` | `{sid, n}` - the page saw a box member's input box empty: type the line, if still due. |
| `POST` | `/api/collab/nudge/enter` | `{sid, n}` - the page saw the box holds the line and nothing else: send the Enter. |
| `POST` | `/api/collab/nudge/undo` | `{sid, n}` - the operator typed in front of the line: take exactly it back out. |
| `POST` | `/api/collab/settings` | `{autoOpenPartners, browserBridge: {show, url, startCommand, keepRunning}}`. |

### Setup

| Method | Path | Does |
|---|---|---|
| `GET` | `/api/setup/state` | What is still missing before a shell may open. |
| `GET` | `/api/setup/browse` | Folder list, for the in-page picker. |
| `POST` | `/api/setup/folder` | Validate and store the working folder. |
| `POST` | `/api/setup/login` | Open a real session running `claude auth login`. |
| `POST` | `/api/setup/complete` | Finish - refuses without a login. |
| `POST` | `/api/setup/vps` | Save address + token + path map; refuses if the box does not answer. |
| `POST` | `/api/setup/reset` | Back to first-run. |

Both handovers are routed **before** the local/VPS split, because they drive both
machines at once. They are also slow by nature, which is why the server is a
`ThreadingHTTPServer` - a handover waiting on the box's Claude never blocks a
keystroke.

---

## Constants that matter

| Constant | Value | Why that number |
|---|---|---|
| `TMUX_SOCKET` | `mlsterm` | A dedicated tmux server, isolated from any other tmux you run. |
| `TMUX_HISTORY` | `50000` | Lines of scrollback kept per session. |
| `VPS_TIMEOUT` | `6 s` | Non-streaming calls to the box. It is one hop away. |
| `_VPS_REFRESH` | `3.0 s` | How often the background poller asks the box - **off the request path**, so a slow box never stalls a local keystroke. |
| `_VPS_STALE` | `25.0 s` | Older than this and the box stops counting as online. |
| SSE read timeout | `45 s` | Three missed 15 s pings. Long enough never to fire on a healthy idle stream, short enough that a woken Mac reconnects promptly instead of freezing. |
| `_WEBSTATE_WORKING_TTL` | `90.0 s` | A `working` hook stamp older than this is ignored - `Stop` does not fire when you interrupt Claude. |
| `BRIEF_TIMEOUT` | `300 s` | A session may be mid-task; the typed prompt queues behind whatever it is doing. |
| `_SUBMIT_DELAY` | `0.9 s` | Between typing a prompt and sending the Enter, so Claude reads it as a submit and not a line break. |
| `PULL_WAIT` | `120 s` | How long to keep fetching for the box's commit - a push and a fetch are two machines racing. |

---

## Repository and git setup

```mermaid
gitGraph
    commit id: "local macOS terminal app"
    commit id: "build + run on macOS"
    commit id: "right-click menu + icon"
    commit id: "rename to Mattdaemon"
    commit id: "status dot fixes"
    commit id: "confirm before closing"
    commit id: "paste + uploads"
    commit id: "VPS sessions in the sidebar"
    commit id: "send a session to the VPS"
    commit id: "first-run setup + wall"
    commit id: "copy + bring back from VPS"
    commit id: "stable signing identity"
```

| | |
|---|---|
| **Remote** | `https://github.com/Sivertsen0007/Mattdaemon` (private) |
| **Branch** | `main` |
| **Working copy** | `~/Documents/Mattdaemon` |
| **History** | 12 commits, complete |

### Where it came from

The app was built inside the AI-Hub monorepo, at
`clients/_self/Work/dev/mac-terminal`, on the branch `feat/mac-terminal-app`. It was
split out with history intact:

```sh
git subtree split -P clients/_self/Work/dev/mac-terminal -b mattdaemon-split
git init -b main ~/Documents/Mattdaemon
git -C ~/Documents/Mattdaemon fetch ~/Documents/AI-Hub mattdaemon-split
git -C ~/Documents/Mattdaemon reset --hard FETCH_HEAD
```

`subtree split` rewrites each commit that touched that folder into a commit whose root
*is* that folder, so all ten original commits survived with their messages and dates.
Fetching a single branch into a fresh repo brings only the objects reachable from it -
the result is 480 KB of `.git`, not a copy of the monorepo.

**Why split it at all:** the README tells other people to `git clone` and build. A
clone of AI-Hub would hand them every client's data, `state.json` and the rest. The
app also has its own release cadence, and its branch was never going to merge into
AI-Hub's `main` - which is also why nothing had to be deleted over there: the app only
ever existed on that feature branch.

### What is deliberately not committed

| Path | Why |
|---|---|
| `mts-config.json` | Can hold a live VPS token. Gitignored; `build.sh` **fails the build** if one ever ends up in `Contents/Resources`. |
| `macapp/build/`, `macapp/.build/` | Build output. |
| `__pycache__/`, `*.pyc` | Obviously. |
| `box/`, `.claude/`, `audit/2026-11-27-*`, `test_scroll_vps_oldbox.py`, `RELEASING-PRIVATE.md` | Private: the VPS engine copies, test agents, audit reports and the box deploy checklist. Listed once in `scripts/private-paths`, which the export and `release.sh` both read; the export takes only what `scripts/public-paths` allows. |

The example VPS address in the source is `192.0.2.10` / `203.0.113.10` - reserved
documentation ranges, not anybody's box.

---

## Testing

Nothing here is mocked at the layer that matters: the shells are real shells, the
clipboard is the real clipboard, and the repositories are real repositories.

| Command | Needs | Proves |
|---|---|---|
| `python3 server.py --selftest` | tmux | Boots the real loopback server, starts a tmux session, streams its output, types an `echo` of a token, and confirms that token round-trips back out of a real shell. Also that `GET /` serves the real UI and every asset it references returns 200 with the right content type. |
| `python3 server.py --selftest-multi` | tmux | Drives two real shells down one merged stream and asserts each one's output is tagged with its own session, and never with the other. |
| `python3 server.py --selftest-setup` | nothing | 17 checks against a throwaway config (`MTS_CONFIG`): a fresh install needs setup, a shell is refused until it is finished, a bad folder is rejected, a real one takes effect without a restart, a VPS that does not answer is not saved, `complete` refuses without a login, `reset` returns to first-run, and the config is written `0600`. |
| `python3 server.py --selftest-handover` | git | 20 checks: the path map read backwards (longest prefix wins, unmapped is refused, out-and-back lands where it started), the brief's header, where the box is told to write it, and the git step **against real throwaway repositories** - clean clone fast-forwards and the file appears; dirty clone fetches but does not merge and the user's file is untouched; an unpushed commit is reported rather than waited on for ever. |
| Playwright pass | Chromium | Opens a session, echoes a token, **drags the mouse across it**, and asserts the *system clipboard* now holds exactly that text - from a clipboard deliberately loaded with something else first, so "it was already there" cannot pass for a copy. Then clears it and proves ⌘C does the same. Also walks the setup card as a new user. |
| `python3 test_terminal_worktree.py` | git | 74 checks against real throwaway repositories: a worktree group is created on the branch and repo you pick, dispose cannot escape its own folder (`../../repo`, `..`, `/etc` are all refused), your own checkout and its `.env` are never touched, and a disposed worktree's branch survives by default so commits are not binned by a cleanup. |
| `python3 test_webneed.py` | tmux | 23 checks on the status hook and its reader, end to end: a real tmux server on its own socket, the hook invoked exactly as Claude Code invokes it (event in argv, JSON on stdin), and `all_states` on the other side. Proves `ExitPlanMode` reads as a plan where the pane cannot tell, that a headline carrying pipes or tabs cannot break the field the stamp travels in, that `Stop` / `PostToolUse` clear it, and that a green or yellow session is never asked what it wants. |
| `python3 test_release.py` | git | `release.sh` on a scratch repo with stand-in `gh`, `codesign` and build: the order tests, build, signature check, draft, tag, publish; a failure at any step leaves nothing half done; a private tree is refused. |
| `python3 test_export_public.py` | git | `scripts/export-public.sh` and the secret scan on scratch repos: only `scripts/public-paths` goes through, every new file is approved by name, a copy of a box or agent file (whole, re-indented or a 20-line part) is refused, `box/` and `.claude/` are taken out at any depth, a planted token, key, Bearer value, password, e-mail, `/Users/<name>` path or bad symlink stops it, the commit message carries counts only and is scanned, `--apply` makes one commit and never pushes. |
| `python3 test_update_offer.py` | signing key | v0.4.0 is offered to, and installed by, v0.3.1 (with its own updater) and the v0.3.90 / v0.3.91 test builds. |
| `swift build -c release` | Xcode CLT | The app compiles with the bridge. macOS only. |

`./run-tests.sh` runs every test and selftest, one at a time, each on a tmux
server of its own (`TESTING.md` covers trying a build before it is released).

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Asked for file access again after a rebuild | Ad-hoc signature - the grant was pinned to the binary hash | `./macapp/make-signing-cert.sh`, rebuild, grant once more. It sticks from then on. |
| Still asked, even after signing | The tmux server was started by an older copy of the app | Quit, `tmux -L mlsterm kill-server` (ends local sessions), reopen. Or add `~/.local/bin/tmux` to Full Disk Access. |
| "Could not copy - the browser blocked it" | No native bridge and `navigator.clipboard` refused | You are in a browser on a non-secure origin. Use `127.0.0.1`, not a LAN IP. |
| Handover: *no local path is mapped for …* | The folder has no entry in `path_map` | Settings → VPS → Folder mapping. Refusing beats dropping the session somewhere unrelated. |
| Handover: *did not produce a brief within 300s* | The far session is mid-task, waiting on a permission prompt, or its folder is outside what its terminal can serve | Answer the prompt over there and try again. |
| Handover: *commit never arrived* | The box could not push | Check its git remote and permissions; the brief says what it managed. |
| A plan finished and no browser window appeared | The app is older than the page it is serving | `openExternal` is a bridge command; a build from before it falls back to `window.open`, which WebKit drops without a user gesture. Rebuild: `./macapp/build.sh`. Clicking **Plan** still works meanwhile. |
| Terminal frozen after the Mac wakes | The SSE relay died with the connection | It reconnects itself within 45 s. |
| Gatekeeper refuses a copied `.app` | Ad-hoc / self-signed, from another Mac | Right-click → **Open** the first time, or `xattr -dr com.apple.quarantine Mattdaemon.app`. |
| Second launch does nothing | Single-instance guard | It asks the running copy to show its window instead. If that one lost its window, this is what brings it back. |

---

## Give it to someone else

The `.app` is self-contained and personal to nobody: no folder, no login, no token
travels with it. Copy `build/Mattdaemon.app` across and it opens on the setup card for
whoever launches it, against **their own** Claude subscription.

- Everything personal lives in `~/Library/Application Support/MLSuiteTerminal/`, which
  is per user and never inside the bundle. `build.sh` fails the build if a
  `mts-config.json` ever ends up in `Contents/Resources`.
- The Claude login is Claude Code's own, in their Keychain. This app only asks it who
  is signed in; it never handles a credential itself.
- They need Claude Code and tmux installed; step 1 of setup tells them so, with the
  command to fix it.
- To hand over your own copy, or to test the first-run experience:
  **Settings → Run first-time setup again.**

---

## Design decisions

The short version of why it is shaped like this.

| Decision | Because |
|---|---|
| **tmux, not a pty per browser tab** | The whole point is that closing the window does not stop the work. |
| **One HTML file, no build step** | The front end can be edited and reloaded (⌘R) without a toolchain. A terminal app that needs `npm install` to fix a colour is a worse terminal app. |
| **Loopback only** | There is no authentication, and there does not need to be, because there is nothing to reach. |
| **The VPS token stays server-side** | The page never holds it, so a bug in the page cannot leak it, and it never travels inside the `.app`. |
| **The box is polled on its own thread** | Asking it inside a request made every local answer wait on a network hop. Six of those held every connection the browser had, and the app got stickier the longer it ran. |
| **Handovers are handoffs** | A process cannot move between machines. Pretending otherwise would mean lying about what arrived. |
| **Refuse rather than guess** | An unmapped folder, a missing commit, a dirty tree: each is reported, not worked around. Wrong-but-quiet is the expensive failure. |
| **The dot tracks the main loop only** | A background agent still churning is not a session that needs you. Reading it as busy cost hours of a done session looking unfinished. |
| **No launchd agent** | Running at login would be convenient, and installing a background agent nobody asked for is not a thing to do quietly. Described in the history if it is ever wanted. |
