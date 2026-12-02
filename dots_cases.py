"""Pane fixtures for the status-dot tests, shared by test_dots.py (Mac engine)
and box/tests/test_box_dots.py (box engine), so both engines answer the same
screens. Not a test itself (no test_ prefix) and not shipped in the app bundle.

These are the s04 verifier's repros (repro_far.py, named.py, craft2.py): each
entry is (label, screen rows, foreground cmd, stamp, expected dot). A stamp is
"" or (kind, age in seconds), turned into `kind:epoch` at run time.
"""
import glob
import os

RULE80 = "─" * 80


def frame(width, status=None, footer=None, typed="❯ ", title=None):
    """Claude's bottom frame. `title` draws a renamed session's top rule."""
    rule = "─" * width
    top = rule if not title else "─" * (width - len(title) - 4) + " " + title + " ──"
    return (list(status or []) + [top, typed, rule]
            + list(footer or ["  Opus 5.5 | repo:main | 25%", "  ⏵⏵ auto mode on (shift+tab to cycle)"]))


T = ["⏺ Some earlier reply text here.", "", "✻ Brewed for 1m 3s", ""]


def perm(width):
    return ["─" * width, " Bash command", "", "   npm run deploy", "   Deploy", "",
            " Do you want to proceed?", " ❯ 1. Yes",
            "   2. Yes, and don't ask again for npm run deploy commands in /x",
            "   3. No, and tell Claude what to do differently (esc)", "",
            " Esc to cancel · Tab to add additional instructions"]


# A copy of the frame inside the transcript: tool output (indented under ⎿).
FAKE = ["⏺ Bash(tmux capture-pane -p -t web-x)", "  ⎿  captured:",
        "     ────────────────────────────────────────", "     ❯ ",
        "     ────────────────────────────────────────", "       Opus 5.5 | repo:main | 25%",
        "       ⏵⏵ auto mode on · esc to interrupt", ""]
FAKE_NOESC = ["⏺ Bash(cat fixture.txt)", "  ⎿  fixture:", "     ────────────────────────────────────────",
              "     ❯ ", "     ────────────────────────────────────────", ""]
ASK = [RULE80, "←  ☐ Scope  ☐ When  ✔ Submit  →", "", "Which scope should the fix cover?", "",
       "❯ 1. Mac only", "     Only the engine on the Mac", "  2. Box only", "     Only the VPS copy",
       "  3. Both", "     Mac and box", "  4. Type something.", RULE80, "  5. Chat about this", "",
       "Enter to select · Tab/Arrow keys to navigate · Esc to cancel"]
PLAN = ["╭" + "─" * 78 + "╮", "│ Ready to code?" + " " * 63 + "│",
        "│ Here is Claude's plan:" + " " * 55 + "│", "╰" + "─" * 78 + "╯", " Would you like to proceed?", "",
        " ❯ 1. Yes, and auto-accept edits", "   2. Yes, and manually approve edits", "   3. No, keep planning"]
# A frame drawn as a diagram in a reply (indented), as in repro_far.py.
DIAGRAM = ["⏺ The frame the engine reads looks like this:", "",
           "  ✻ Precipitating… (59s · ↓ 334 tokens)", "  ──────────────────────────────────────────",
           "  ❯ what you are typing", "  ──────────────────────────────────────────",
           "    Opus | repo:main | 25%", "    ⏵⏵ auto mode on · esc to interrupt · ↓ to manage", "",
           "  Shall I go ahead and change it?", ""]
EDIT_PERM = (["─" * 100] + ["   ctx line %d" % i for i in range(25)]
             + [" Edit file", " terminal_manager.py", "", "  12  - old", "  12  + new", "",
                " Do you want to make this edit to terminal_manager.py?", " ❯ 1. Yes",
                "   2. Yes, allow all edits during this session (shift+tab)",
                "   3. No, and tell Claude what to do differently (esc)"])
LONG_ASK = (["─" * 100] + ["  desc line %d" % i for i in range(25)]
            + ["─" * 100, "☐ Approach", "", "Which fix do you want?", "", "❯ 1. Narrow", "  2. Broad",
               "─" * 100, "  3. Chat about this", "", "Enter to select · Esc to cancel"])
MCP_INPUT = ["─" * 100, " MCP server \"rea\" requests input", "", " Server URL:", " > ", "",
             "Enter to submit · Esc to cancel"]
# AskUserQuestion with long option descriptions in a tall pane (tallask.sh).
TALL_ASK = (["─" * 41, "☐ Approach", "", "Which approach?", "", "❯ 1. Narrow"]
            + ["     desc A line %d" % i for i in range(1, 5)]
            + sum([["  %d. Option %d" % (o, o)] + ["     desc line %d" % i for i in range(1, 5)]
                   for o in (2, 3, 4)], [])
            + ["─" * 41, "  5. Chat about this", "",
               "Enter to select · Tab/Arrow keys to navigate · Esc to cancel"])
NAMED_RAIL = ["  Opus 5.5 | AI-Hub:main | 31%", "  ⏵⏵ auto mode on · 5 background tasks · ↓ to manage",
              "  ⏺ main", "  ◯ general-purpose  Running tests   1m · ↓ 2k tokens"]
ESC_TURN = ["⏺ Bash(npm test)", "  ⎿  Interrupted · What should Claude do instead?", ""]

C = "2.1.330"
CASES = [
    ("idle 80", T + frame(80), C, "", "idle"),
    ("idle 40", T + frame(40), C, "", "idle"),
    ("idle 150", T + frame(150), C, "", "idle"),
    ("working spinner", T + frame(80, status=["✻ Precipitating… (59s · ↓ 334 tokens)"]), C, "", "working"),
    ("working spinner, multi-word verb + todo",
     T + frame(80, status=["✶ Running the test suite… (3m 2s · ↓ 5k tokens)", "  ⎿  ☐ Run tests"]),
     C, "", "working"),
    ("working footer esc", T + frame(80, footer=["  Opus", "  ⏵⏵ auto mode on · esc to interrupt"]),
     C, "", "working"),
    ("working tool, stale stamp", T + ["⏺ Bash(sleep 300)", "  ⎿  Running…", ""]
     + frame(80, status=["✻ Hullaballooing… (2m 3s · ↓ 1.2k tokens)"]), C, ("working", 200), "working"),
    ("perm 80", T + perm(80), C, ("attention", 0), "attention"),
    ("perm 40", T + perm(40), C, ("attention", 0), "attention"),
    ("perm with a long command", T + ["─" * 80, " Bash command", ""]
     + ["   line %d of a long heredoc" % i for i in range(40)] + perm(80)[5:], C, ("attention", 0), "attention"),
    ("perm under a fake frame with esc in the transcript", T + FAKE + perm(80), C, ("attention", 0), "attention"),
    ("unknown dialog under a fake frame, stamp only", T + FAKE_NOESC
     + ["─" * 80, " Some new dialog", "", " Choose wisely", " › Allow", " › Deny"], C, ("attention", 0), "attention"),
    ("question, several options", T + ASK, C, ("attention", 0), "attention"),
    ("question, option 5 selected", T + [ln.replace("❯ 1.", "  1.").replace("  5. Chat", "❯ 5. Chat")
                                         for ln in ASK], C, ("attention", 0), "attention"),
    ("plan approval", T + PLAN, C, ("attention", 0), "attention"),
    ("y/n installer", ["Do you want to continue? [Y/n] "], "bash", "", "attention"),
    ("stale attention, input box back", T + frame(80), C, ("attention", 30), "idle"),
    ("renamed session, stale attention", T + frame(140, title="my-session"), C, ("attention", 30), "idle"),
    ("renamed session + fake esc frame in the transcript", T + FAKE + ["⏺ done."] + frame(140, title="my-session"),
     C, ("idle", 0), "idle"),
    ("esc in prose", ["⏺ The footer says esc to interrupt while it works.", "  * Loading… (see below)"]
     + frame(80), C, "", "idle"),
    ("interrupted", T + ["⏺ Bash(x)", "  ⎿  Interrupted · What should Claude do instead?", ""] + frame(80),
     C, ("working", 0), "idle"),
    ("codex working", ["› fix it", "", "• Working (12s • esc to interrupt)", "", "› Ask Codex",
                       "  ? for shortcuts"], "codex", "", "working"),
    ("codex approval", ["Would you like to run the following command?", "  $ rm -rf x", "› 1. Yes, proceed",
                        "  2. No, and tell Codex what to do differently",
                        "  Press enter to confirm or esc to cancel"], "codex", "", "attention"),
    # repro_far.py: a frame diagram in a reply must not outrank the real dialog.
    ("diagram reply + real Edit permission", DIAGRAM + ["⏺ Update(terminal_manager.py)"] + EDIT_PERM,
     C, ("attention", 0), "attention"),
    ("diagram reply + AskUserQuestion", DIAGRAM + LONG_ASK, C, ("attention", 0), "attention"),
    ("diagram (no esc) + a stamp-only MCP input dialog",
     [ln for ln in DIAGRAM if "esc to" not in ln] + MCP_INPUT, C, ("attention", 0), "attention"),
    # named.py: a renamed session's titled rule is still the frame.
    ("renamed session + Esc mid-turn", ESC_TURN + [("─" * 126) + " my-session ──", "❯ ", "─" * 140] + NAMED_RAIL,
     C, ("working", 5), "idle"),
    ("unnamed + Esc mid-turn", ESC_TURN + ["─" * 140, "❯ ", "─" * 140] + NAMED_RAIL, C, ("working", 5), "idle"),
    # tallask.sh: a question whose first option sits far up a tall pane.
    ("tall question with long descriptions", TALL_ASK, C, ("attention", 0), "attention"),
]


def stamp_for(ws, now):
    if not ws:
        return ""
    kind, age = ws
    return "%s:%d" % (kind, int(now - age))


# ── False reds (the s04 re-verify, fr.py): ordinary chat that quotes prompt
# wording while Claude's real input box is on screen. Never red: that box is
# hidden while any permission, plan or question is open.
_FR_FRAME = ["─" * 120, "❯ ", "─" * 120, "  Opus 5.5 | repo:main | 20%", "  ⏵⏵ auto mode on (shift+tab to cycle)"]
_FR_WORK = (["✻ Precipitating… (12s · ↓ 300 tokens)"] + _FR_FRAME[:4]
            + ["  ⏵⏵ auto mode on · esc to interrupt"])
_FR_TEXT = {
    "do you want to": ["⏺ Done. Do you want to ship it now or wait for QA?"],
    "(y/n)": ["⏺ The installer asks Continue? (y/n) - answer y."],
    "1. Yes list": ["⏺ Pick one:", "❯ 1. Yes, ship it"],
    "numbered reply": ["⏺ Two options:", "  1. Yes - ship", "  2. No - wait"],
    "enter to select": ["⏺ The question box footer says Enter to select · Esc to cancel."],
    "would you like to proceed": ["⏺ Claude shows 'Would you like to proceed?' on a plan."],
}
for _k, _v in _FR_TEXT.items():
    CASES.append(("false red, idle: %s in a reply" % _k, _v + ["", "✻ Brewed for 3s", ""] + _FR_FRAME,
                  C, ("idle", 0), "idle"))
    CASES.append(("false red, working: %s in a reply" % _k, _v + [""] + _FR_WORK, C, ("working", 0), "working"))
CASES.append(("false red: you typed '1. fix the footer' in the input box",
              ["⏺ ok", "─" * 120, "❯ 1. fix the footer"] + _FR_FRAME[2:], C, ("idle", 0), "idle"))
# The two live false reds, rebuilt with neutral text in the same shapes.
# Box web-48172fff5b81: a "●" transcript, "What do you want to do?" right above
# the input box, a right-aligned notice, the manual-mode footer.
CASES.append(("live false red (box): 'What do you want to do?' above the input box",
              ["● Ready. What do you want to do?", "", "✻ Cooked for 1s", "",
               "※ recap: shop rebuild is paused. Do you want to continue later? (y/n)",
               " " * 70 + "✘ Auto-update failed: no write permission",
               "─" * 120, "❯ ", "─" * 120, "  ⏸ manual mode on · ? for shortcuts · ← for agents"],
              "claude", ("idle", 0), "idle"))
# Mac coordinator: the agent rail has the focus, so its caret sits in column 0
# under the input box ("❯ ⏺ main").
CASES.append(("live false red (Mac): agent rail focused, its caret in column 0",
              ["  Do you want to proceed with the next step?", "", "✻ Waiting for 3 background agents to finish", "",
               "─" * 146, "❯ how far along are we?", "─" * 146, "  Opus 5.5 | repo:main | 34%",
               "  ↑/↓ to select", "", "❯ ⏺ main",
               "  ◯ general-purpose  Patching the server          10m 32s · ↓ 203.3k tokens",
               "  ◯ general-purpose  Verify the status dots          29s · ↓ 161.7k tokens"],
              C, ("working", 0), "working"))
# True red with the box's "●" transcript marker above a permission box.
CASES.append(("● transcript + permission box (box Claude)", ["● Bash(rm -rf build)"] + perm(120)[:-1],
              "claude", ("attention", 0), "attention"))

# Final sweep N2: a pane without Claude's frame whose last rows merely print a
# status-row-shaped line. Not the live status of any agent.
_GREP = ['$ grep -n "· esc to interrupt" terminal_manager.py',
         "terminal_manager.py:748:#       ⏵⏵ auto mode on · esc to interrupt · ↓ to manage", "$ "]
CASES += [
    ("N2: grep output with '· esc to interrupt' in a plain shell", _GREP, "bash", "", "idle"),
    ("N2: the same grep under a stale working stamp", _GREP, "bash", ("working", 5), "idle"),
    ("N2: a cat'd spinner row with its timer in a plain shell",
     ["$ cat capture.txt", "✻ Thinking… (3s · esc to interrupt)", "$ "], "zsh", "", "idle"),
    ("N2: a cat'd Codex status row in a plain shell",
     ["$ cat codex.log", "• Working (12s • esc to interrupt)", "$ "], "bash", "", "idle"),
    ("N2: Codex printing the grep in its transcript, idle at its prompt",
     ["• Ran grep -n esc", "  └ terminal_manager.py:748: # ⏵⏵ auto mode on · esc to interrupt",
      "", "› Ask Codex to do anything", "", "  ? for shortcuts"], "codex", "", "idle"),
    ("N2: Codex's real status row still reads working",
     ["› fix it", "", "• Working (12s • esc to interrupt)", "", "› Ask Codex"],
     "codex", "", "working"),
]
# Final sweep N3: a numbered list typed into Claude's input box (shift-Enter
# between items; Claude indents continuation rows by two spaces).
_TYPED_LIST = ["─" * 40, "❯ 1. first point", "  2. second point", "─" * 40,
               "  Opus 5.5 | repo:main | 25%"]
CASES += [
    ("N3: a numbered list typed in the input box, quiet bash, no stamp", _TYPED_LIST, "bash", "", "idle"),
    ("N3: the same in a Claude pane, idle stamp", T + _TYPED_LIST, C, ("idle", 0), "idle"),
    ("N3: three typed items with a footer and a rail", T + ["─" * 80, "❯ 1. one", "  2. two", "  3. three",
                                                        "─" * 80] + NAMED_RAIL, C, "", "idle"),
    ("N3 guard: a pick-one list right under a rule, its last option below the closing rule",
     T + [RULE80, "❯ 1. Mac only", "  2. Box only", RULE80, "  3. Chat about this"], C, ("attention", 0),
     "attention"),
]


# ── The saved live samples (the re-verify's poll2/: real panes of real
# sessions, not committed because they are the user's own transcripts). When
# the folder is there, every sample must come out not-red unless it shows a box.
# Point MTS_DOTS_SAMPLES at the poll2/ folder to run them; without it they are
# skipped (no personal path is baked in here).
LIVE_SAMPLES = os.environ.get("MTS_DOTS_SAMPLES") or ""


def live_samples():
    """[(label, raw pane text, cmd, webstate)] from LIVE_SAMPLES, or []."""
    out = []
    if not LIVE_SAMPLES:
        return out
    for f in sorted(glob.glob(os.path.join(LIVE_SAMPLES, "mac", "*.txt"))):
        try:
            meta = open(f[:-4] + ".meta").read().strip().split("|")
            out.append(("mac " + os.path.basename(f), open(f).read(), meta[0], meta[1]))
        except (OSError, IndexError):
            continue
    for f in sorted(glob.glob(os.path.join(LIVE_SAMPLES, "box", "all.*.txt"))):
        for chunk in open(f).read().split("@@@@ ")[1:]:
            head, _, body = chunk.partition("\n")
            parts = head.split("|")
            if len(parts) >= 3:
                out.append(("box %s %s" % (os.path.basename(f), parts[0]), body, parts[1], parts[2]))
    return out
