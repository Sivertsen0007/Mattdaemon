Mattdaemon 0.4.0 is a stability release with one new feature, the Agents panel. Nothing about how you already work changes; a lot of small things that went wrong now go right. Your sessions keep running through the update, as always.

Agents (new)
- An Agents section in the sidebar lists your agents, with the same status dots as your sessions. Running agents sit on top; the rest fold away under Not running.
- Click an agent to open it as its own session, on this Mac or on the VPS.
- Drag an agent onto a pane to show it there. If it is not running yet, it is started and lands in that pane.
- An agent running on both the Mac and the VPS shows a mac and a vps label. Click either to go to that session.
- Right-click an agent to open it on the Mac or the VPS, go to it, or close it.
- Each agent shows its face, what it is busy with, and how many items are waiting for you. The list keeps itself up to date.
- Connect your own agents in Settings > Agents.

Scrolling
- Scrolling back in a fullscreen Claude session works with the mouse wheel and the trackpad, every time, including after a reconnect or after the app has been in the background.
- Scrolling stops cleanly at the top and the bottom. It no longer jumps, sticks, or types stray characters into the session.
- Typing always takes you out of scroll-back and back to the prompt.
- The same holds for VPS sessions.

Status dots
- Green means done and waiting for you, yellow working, red needs you, grey offline or ended.
- No more dots stuck on yellow when Claude is idle, or on red after you have answered.
- Subagents are counted properly: a session stays yellow while its subagents run and turns green when the last one is back.
- A session you exit turns grey straight away.

Version label and updates
- The sidebar shows the version you are running. Click it to open Settings > About & updates.
- Check for updates answers within a few seconds and says plainly what it found: a new version, "You have the latest version", or what went wrong.
- Skip this version now lasts a week, after which the update is offered again.
- If an update ever fails half way, the previous app is put back and Settings tells you what happened.
- Settings can take you back to the version you had before (see "Going back" below).

Status hooks
- The hooks that drive the status dots now come with the app. When they are out of date, the version label shows a small dot and Settings offers Update hooks.
- One click backs up your current hook files and settings, then updates them. A hook you changed yourself is never replaced without asking you first, and nothing is ever updated without you saying so.
- After updating the hooks, restart your Claude Code sessions once so they pick them up.

VPS sessions: speed and typing
- The connection to the VPS is kept open between keystrokes, so typing and scrolling respond faster.
- Every key arrives once, in order: no lost or doubled characters, no pastes run together, even on a slow or patchy connection.
- Idle sessions stay connected instead of dropping quietly.
- When something does fail, you are told, rather than left looking at a frozen screen.

Sessions and data safety
- Moving a session between the Mac and the VPS, and back, never overwrites newer work, and the handover is safer with unusual folder names.
- Moving a session from the VPS to the Mac starts Claude again, instead of leaving a bare prompt.
- Session names are cleaned up as they are made, and renames stick.
- Worktrees: the form shows the branch name before you press Create, and worktrees and their settings are written safely even when several are made at once.
- If the engine stops responding, anything you type says it was not sent, instead of vanishing.
- A session no longer sits small in the top corner of its pane, with its lines cut off, after a reconnect.

Security
- The engine only takes instructions from Mattdaemon's own window. A web page open in your browser can no longer send it commands.
- Updates are still only installed when they are signed by the same certificate as the app you are running, and match the checksum GitHub publishes.

Going back
- Settings > About & updates > Go back to v0.3.1 (or to whichever version you updated from) puts the previous app back, with your sessions still running. The previous copy is kept until the next update.
- Or download any earlier release from https://github.com/Sivertsen0007/Mattdaemon/releases, unzip it into ~/Applications in place of the current app, and start it.
- Going back changes only the app, not the status hooks. If the dots misbehave on the older version, copy your previous hook files back from ~/Library/Application Support/MLSuiteTerminal/hook-backups/ (made when you clicked Update hooks) and restart your Claude Code sessions.
