// Mattdaemon Browser Agent - bridge daemon (local mode).
//
// A long-running process on your machine. It runs a WebSocket server on
// localhost that two kinds of clients connect to:
//   - browser extensions (role: "extension") - one per connected browser /
//     profile, the hands. Commands go to the *selected* one (see browsers below)
//   - controllers (role: "controller") - the terminal CLI now; the VPS
//     tunnel later (M4). They send commands and get results back.
//
// Flow:  controller --command--> bridge --rules.check--> extension --> page
//                   <--result--            <--audit.log--
//
// Run:   node bridge.mjs            (defaults to 127.0.0.1:8777)
// Deps:  npm i ws

import { WebSocketServer } from "ws";
import { execFile } from "node:child_process";
import { checkCommand, defaultPolicy } from "./rules.mjs";
import { logEvent } from "./audit.mjs";
import { makeApprover } from "./approvals.mjs";
import { SkillStore, LEVEL_NAME } from "./skills.mjs";
import { replaySkill } from "./runner.mjs";
import { stepFrom, planStep, parameterize } from "./steps.mjs";
import { mkdir, writeFile } from "node:fs/promises";
import { join as joinPath, dirname as dirOf } from "node:path";
import { fileURLToPath as toPath } from "node:url";

const HOST = process.env.BA_HOST || "127.0.0.1";
const PORT = Number(process.env.BA_PORT || 8777);

const policy = defaultPolicy();
// Every connected browser (Chrome, Brave, Edge, other profiles...) runs its own
// copy of the extension. Commands go to ONE of them:
//   1. the browser picked with `use-browser` (sticky while it stays connected)
//   2. else the browser where the user most recently dedicated a window
//      (clicked the Mattdaemon icon)
//   3. else the most recently connected browser
const browsers = new Map();           // instanceId -> { ws, brand, label, version, dedicated, windowId, since, dedicatedAt }
let pinnedBrowser = null;             // instanceId chosen with use-browser
function selected() {
  if (pinnedBrowser && browsers.has(pinnedBrowser)) return browsers.get(pinnedBrowser);
  const all = [...browsers.values()];
  const dedicated = all.filter(b => b.dedicated).sort((a, b) => b.dedicatedAt - a.dedicatedAt);
  if (dedicated.length) return dedicated[0];
  return all.sort((a, b) => b.since - a.since)[0] || null;
}
const extensionWs = () => selected()?.ws || null;
function browserView(b) {
  return { id: b.id, brand: b.brand, label: b.label, version: b.version, install: b.install || "", dedicated: b.dedicated, windowId: b.windowId, selected: selected() === b, pinned: pinnedBrowser === b.id };
}
// "work", "Brave", "a1b2" -> instanceId: match label, brand, or id prefix
function findBrowser(key) {
  const k = String(key || "").toLowerCase();
  const all = [...browsers.values()];
  return all.find(b => b.id === key) || all.find(b => (b.label || "").toLowerCase() === k)
    || all.find(b => (b.brand || "").toLowerCase() === k) || all.find(b => b.id.startsWith(key)) || null;
}
const controllers = new Set();        // CLI / tunnel sockets
const pending = new Map();            // command id -> { resolve, timer }
let nextId = 1;
const ctx = { currentUrl: "" };
const lastTab = new Map();            // browser instanceId -> tab the agent was working in
const approve = makeApprover(() => policy);
const skills = new SkillStore(process.env.BA_SKILLS_DIR || undefined);
let recording = { active: false, name: null }; // when active, acts are appended to a skill

// Commands that change the page (vs. read it). A skill marked risk "read" may
// not run these; risk "money" asks a human before every one of them.
const ACTING = new Set(["click", "type", "click_sel", "type_sel", "mouse_click", "drag", "key", "insert_text", "paste",
  "paste_clip", "set_value", "upload", "drop_files", "cut", "close_tab"]);

// Secrets (passwords typed by the agent) never reach the audit log or the
// approval files: commands marked secret are logged with the text blanked.
function redact(command) {
  if (!command?.secret) return command;
  return { ...command, text: "[redacted]" };
}

// "Watch me": the human's own steps stream in from the extension.
// Steps arrive fast (click, then text a moment later); writes go through one
// queue so no step overwrites another.
let watched = { name: null, steps: 0 };
const WATCH_DIR = joinPath(dirOf(toPath(import.meta.url)), "..", "out", "watch");
let watchQueue = Promise.resolve();
const enqueue = (fn) => (watchQueue = watchQueue.then(fn).catch((e) => console.log("[bridge] watch write failed", e.message)));

// policy.auditShots: a screenshot after every action, saved next to the audit
// log so a run can be reviewed step by step.
const SHOTS_DIR = joinPath(dirOf(toPath(import.meta.url)), "..", "out", "audit-shots");
async function auditShot(command, id) {
  if (!policy.auditShots || !ACTING.has(command.type)) return;
  const r = await send({ type: "screenshot" }, nextId++, 15000);
  if (!r.ok || !r.dataUrl) return;
  await mkdir(SHOTS_DIR, { recursive: true });
  const file = joinPath(SHOTS_DIR, `${Date.now()}-${id}-${command.type}.png`);
  await writeFile(file, Buffer.from(r.dataUrl.split(",")[1], "base64"));
  await logEvent({ phase: "shot", id, command: command.type, file });
}

const wss = new WebSocketServer({ host: HOST, port: PORT });
console.log(`[bridge] listening on ws://${HOST}:${PORT}`);

// The REMOTE door: the VPS reaches this port through the SSH tunnel
// (ssh -R). Remote controllers get every command, macro, skill and watch, but
// never the rules: they can't change the policy (mode, approvals, allowlists)
// or resume a paused agent - only pause it. Extensions can't connect here, and
// every remote command is tagged via=vps in the audit log.
// Only the live bridge (default port) opens it unless BA_REMOTE_PORT says so.
const REMOTE_PORT = Number(process.env.BA_REMOTE_PORT ?? (PORT === 8777 ? 8778 : 0));
let handoffDone = false;   // set by `handoff-done` (from the Mac or the VPS)
const remoteWss = REMOTE_PORT ? new WebSocketServer({ host: HOST, port: REMOTE_PORT }) : null;
if (remoteWss) {
  console.log(`[bridge] remote (VPS) door on ws://${HOST}:${REMOTE_PORT}`);
  remoteWss.on("connection", (ws) => {
    ws.role = "controller";
    ws.remote = true;
    ws.on("message", (raw) => onMessage(ws, raw));
    ws.on("close", () => controllers.delete(ws));
  });
}

// Mac notification (handoff etc.) - shown here, where the human is, even when
// the request comes from the VPS.
function notify(message) {
  if (process.env.BA_NO_NOTIFY) return;
  const safe = String(message).replace(/["\\]/g, "'").slice(0, 200);
  execFile("osascript", ["-e", `display notification "${safe}" with title "Mattdaemon Browser Agent" sound name "Glass"`], () => {});
}

wss.on("connection", (ws) => {
  ws.role = "controller"; // until it says otherwise
  ws.on("message", (raw) => onMessage(ws, raw));
  ws.on("close", () => {
    controllers.delete(ws);
    if (ws.role === "extension" && browsers.get(ws.instanceId)?.ws === ws) {
      browsers.delete(ws.instanceId);
      console.log("[bridge] extension disconnected", ws.instanceId);
    }
  });
});

function onMessage(ws, raw) {
  let msg;
  try { msg = JSON.parse(raw.toString()); } catch { return; }

  // Extension handshake + replies (never through the remote door).
  if (msg.type === "hello" && msg.role === "extension" && ws.remote) {
    try { ws.close(); } catch {}
    return;
  }
  if (msg.type === "hello" && msg.role === "extension") {
    ws.role = "extension";
    ws.instanceId = msg.instanceId || `anon-${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
    browsers.set(ws.instanceId, {
      ws, id: ws.instanceId, brand: msg.brand || "Chrome", label: msg.label || "", version: msg.version || "", install: msg.install || "",
      dedicated: !!msg.dedicated, windowId: msg.windowId ?? null, since: Date.now(), dedicatedAt: msg.dedicated ? Date.now() : 0
    });
    console.log("[bridge] extension connected", msg.version || "", msg.brand || "", msg.label || ws.instanceId);
    // An extension reload forgets its tab; give it back the one the agent was
    // using (it refuses to guess - see ensureTab in background.js).
    const last = lastTab.get(ws.instanceId);
    if (last != null) setTimeout(() => send({ type: "use_tab", tabId: last }, nextId++, 5000), 300);
    return;
  }
  if (ws.role === "extension") {
    if (msg.type === "heartbeat" || msg.type === "pong") return;
    if (msg.type === "dedicated") {
      const b = browsers.get(ws.instanceId);
      if (b) {
        b.dedicated = !!msg.on; b.windowId = msg.windowId ?? null;
        if (msg.on) b.dedicatedAt = Date.now();
        if (msg.label !== undefined) b.label = msg.label;
        console.log(`[bridge] ${b.brand} ${b.label || b.id} ${msg.on ? "dedicated window " + msg.windowId : "released its window"}`);
      }
      return;
    }
    if (msg.type === "watch_started") {
      watched = { name: msg.name, steps: 0 };
      enqueue(() => skills.create(msg.name).then(() => logEvent({ phase: "watch", action: "start", skill: msg.name })));
      console.log(`[bridge] watching the human -> skill "${msg.name}"`);
      return;
    }
    if (msg.type === "watched_step" && msg.name) {
      const step = msg.step;
      watched.steps += 1;
      const n = watched.steps;
      enqueue(async () => {
        // the picture of the click goes to a file; the step only keeps its path
        if (msg.picture) {
          const dir = joinPath(WATCH_DIR, msg.name);
          await mkdir(dir, { recursive: true });
          const file = joinPath(dir, `${String(n).padStart(3, "0")}.png`);
          await writeFile(file, Buffer.from(msg.picture.split(",")[1], "base64"));
          step.picture = file;
        }
        if (msg.page) step.page = msg.page;
      });
      enqueue(() => skills.appendStep(msg.name, step).then(async (sk) => {
        if (step.secret && !(sk.params || []).includes("password")) {
          sk.params = [...(sk.params || []), "password"];
          await skills.save(sk);
        }
        await logEvent({ phase: "watched_step", skill: msg.name, step: step.secret ? { ...step, args: { text: "{{password}}" } } : step });
      }));
      return;
    }
    if (msg.type === "watch_stopped") {
      logEvent({ phase: "watch", action: "stop", skill: msg.name, steps: watched.steps });
      console.log(`[bridge] stopped watching (${watched.steps} steps in "${msg.name}")`);
      return;
    }
    if (msg.type === "human") {
      // The human pressed "Take over" / "Give back" on the toolbar icon.
      policy.paused = msg.action === "pause";
      logEvent({ phase: "human", action: msg.action });
      console.log(`[bridge] human ${msg.action === "pause" ? "took over (agent paused)" : "gave control back"}`);
      return;
    }
    if (msg.type === "result" && pending.has(msg.id)) {
      const p = pending.get(msg.id);
      clearTimeout(p.timer);
      pending.delete(msg.id);
      if (msg.url) ctx.currentUrl = msg.url;
      p.resolve(msg);
    }
    return;
  }

  // Controller commands.
  controllers.add(ws);
  if (ws.remote) {
    if (msg.type === "policy") {
      // remote may only pull the brake
      const p = msg.patch || {};
      if (Object.keys(p).length === 1 && p.paused === true) {
        policy.paused = true;
        logEvent({ phase: "remote_pause" });
        reply(ws, msg.reqId, { ok: true, policy });
      } else {
        logEvent({ phase: "remote_refused", what: "policy", patch: p });
        reply(ws, msg.reqId, { ok: false, reason: "remote_cannot_change_policy", hint: "rules are changed on the Mac only; remote may only pause" });
      }
      return;
    }
    if (msg.type === "command" && msg.command) msg.command.via = "vps";
  }
  if (msg.type === "command") {
    dispatch(msg.command, ws);
  } else if (msg.type === "handoff") {
    // op: reset (a handoff starts) | done (the human is finished) | status
    if (msg.op === "reset") handoffDone = false;
    if (msg.op === "done") { handoffDone = true; logEvent({ phase: "handoff_done" }); }
    reply(ws, msg.reqId, { ok: true, done: handoffDone });
  } else if (msg.type === "notify") {
    notify(msg.message);
    reply(ws, msg.reqId, { ok: true });
  } else if (msg.type === "policy") {
    Object.assign(policy, msg.patch || {});
    reply(ws, msg.reqId, { ok: true, policy });
  } else if (msg.type === "get_policy") {
    reply(ws, msg.reqId, { ok: true, policy });
  } else if (msg.type === "record") {
    recording = { active: !!msg.on, name: msg.name || recording.name };
    if (msg.on && recording.name) skills.create(recording.name).catch(() => {});
    reply(ws, msg.reqId, { ok: true, recording });
  } else if (msg.type === "list_skills") {
    skills.list().then(list =>
      reply(ws, msg.reqId, { ok: true, skills: list.filter(Boolean).map(s => ({ name: s.name, steps: s.steps.length, level: LEVEL_NAME[s.level], cleanStreak: s.cleanStreak, runs: s.runs, params: s.params || [], risk: s.risk || "write" })) }));
  } else if (msg.type === "run_skill") {
    runSkill(msg.name, ws, msg.reqId, msg);
  } else if (msg.type === "watch") {
    // watch <name> / watch-stop: start/stop recording what the human does
    send({ type: "watch_control", on: !!msg.on, name: msg.name }, nextId++).then(async (r) => {
      if (!r.ok || msg.on) { reply(ws, msg.reqId, r); return; }
      await new Promise(res => setTimeout(res, 300));      // let the last steps arrive
      await watchQueue;                                     // ...and be written
      const sk = await skills.get(r.name);
      const page = sk ? await watchPage(sk) : null;
      reply(ws, msg.reqId, { ...r, steps: sk?.steps.length || 0, params: sk?.params || [], page,
        summary: (sk?.steps || []).map(describeStep) });
    });
  } else if (msg.type === "skill_param") {
    editSkill(ws, msg.reqId, msg.name, (sk) => ({ replaced: parameterize(sk, msg.literal, msg.param), params: sk.params }));
  } else if (msg.type === "skill_risk") {
    if (!["read", "write", "money"].includes(msg.risk)) reply(ws, msg.reqId, { ok: false, reason: "risk must be read|write|money" });
    else editSkill(ws, msg.reqId, msg.name, (sk) => { sk.risk = msg.risk; return { risk: sk.risk }; });
  } else if (msg.type === "list_browsers") {
    reply(ws, msg.reqId, { ok: true, browsers: [...browsers.values()].map(browserView) });
  } else if (msg.type === "use_browser") {
    if (!msg.key || msg.key === "auto") {
      pinnedBrowser = null;
      reply(ws, msg.reqId, { ok: true, pinned: null, selected: selected() && browserView(selected()) });
    } else {
      const b = findBrowser(msg.key);
      if (!b) reply(ws, msg.reqId, { ok: false, reason: "no_such_browser", browsers: [...browsers.values()].map(browserView) });
      else { pinnedBrowser = b.id; reply(ws, msg.reqId, { ok: true, selected: browserView(b) }); }
    }
  }
}

// A page that shows what the human did: each step in words, with the picture
// of the click. Written next to the pictures (out/watch/<skill>.html).
function describeStep(st) {
  const L = st.locator || {};
  const what = L.name || L.text || "(unnamed element)";
  if (st.type === "navigate") return `Opened ${st.url}`;
  if (st.type === "mouse_click") return `${st.args?.clickCount === 2 ? "Double-clicked" : "Clicked"} "${what}"${L.role && L.role !== "div" ? ` (${L.role})` : ""}`;
  if (st.type === "insert_text") return st.secret ? "Typed the password (not recorded)" : `Typed "${st.args?.text}"`;
  if (st.type === "key") return st.args?.keys?.join(" ") === "cmd+a Backspace" ? "Cleared the field" : `Pressed ${st.args?.keys?.join(" ")}`;
  if (st.type === "set_value") return `Set "${what}" to ${st.args?.value}`;
  return st.type;
}
async function watchPage(sk) {
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const rel = (f) => f ? f.slice(WATCH_DIR.length + 1) : "";
  const html = `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Watch: ${esc(sk.name)}</title>
<style>:root{--bg:#0e0e10;--fg:#e8e8ec;--mute:#9a9aa3;--line:#2a2a2e;--acc:#3fca7a}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 -apple-system,system-ui,sans-serif;padding:16px;max-width:900px}
h1{font-size:18px}h1 span{color:var(--acc)}ol{padding-left:22px}li{border-top:1px solid var(--line);padding:10px 0}
.page{color:var(--mute);font-size:12px}img{display:block;max-width:100%;border:1px solid var(--line);border-radius:6px;margin-top:6px}</style>
<h1><span>Watch me</span> - ${esc(sk.name)} - ${sk.steps.length} steps</h1><ol>
${sk.steps.map(st => `<li>${esc(describeStep(st))}${st.page ? `<div class="page">${esc(st.page.title)} - ${esc(st.page.url)}</div>` : ""}${st.picture ? `<img src="${esc(rel(st.picture))}">` : ""}</li>`).join("\n")}
</ol>`;
  const file = joinPath(WATCH_DIR, `${sk.name}.html`);
  await mkdir(WATCH_DIR, { recursive: true });
  await writeFile(file, html);
  return file;
}

async function editSkill(ws, reqId, name, fn) {
  const sk = await skills.get(name);
  if (!sk) { reply(ws, reqId, { ok: false, reason: "no_such_skill" }); return; }
  const out = fn(sk);
  await skills.save(sk);
  reply(ws, reqId, { ok: true, name, ...out });
}

// One replay of a skill with a set of params. Every step is rule-checked;
// the skill's risk level tightens that: "read" may not act at all, "money"
// asks a human before every action, even in autopilot.
async function replayOnce(skill, params) {
  const risk = skill.risk || "write";
  const exec = async (step) => {
    let plan;
    try { plan = planStep(step, params); } catch (e) { return { ok: false, error: e.message }; }
    let matchedBy = null, selector = null;
    if (plan.locate) {
      const found = await send(plan.locate, nextId++);
      if (!found.ok) return { ok: false, matchedBy: null };
      matchedBy = found.matchedBy; selector = found.selector;
      plan.command[plan.refField] = found.ref;
      plan.command.name = found.name;
    }
    const command = plan.command;
    const acting = ACTING.has(command.type);
    if (risk === "read" && acting) return { ok: false, error: "read_only_skill" };
    const verdict = checkCommand({ ...command, name: command.name || step.name }, policy, ctx);
    if (!verdict.allow) return { ok: false, matchedBy: null };
    if (verdict.needsApproval || (risk === "money" && acting)) {
      const why = verdict.needsApproval ? verdict : { ...verdict, reason: `skill_risk_money:${skill.name}` };
      const d = await approve(redact(command), why, nextId++);
      if (!d.approved) return { ok: false, matchedBy: null };
    }
    if (policy.dryRun) return { ok: true, matchedBy, selector };
    const id = nextId++;
    const res = await send(command, id);
    if (res.ok) await auditShot(command, id);
    // v1 steps report matchedBy themselves; v2 steps got it from the locate call
    return { ...res, matchedBy: res.matchedBy || matchedBy, selector: res.matchedBy ? res.selector : selector };
  };
  return replaySkill(skill, exec, { onDrift: (d) => logEvent({ phase: "drift_heal", skill: skill.name, ...d }) });
}

// Replay a saved skill through the extension; self-heal + record the outcome.
// With rows, the skill runs once per row (row columns = params).
async function runSkill(name, ws, reqId, opts = {}) {
  const skill = await skills.get(name);
  if (!skill) { reply(ws, reqId, { ok: false, reason: "no_such_skill" }); return; }
  if (!extensionWs()) { reply(ws, reqId, { ok: false, reason: "no_extension_connected" }); return; }

  const rows = Array.isArray(opts.rows) && opts.rows.length ? opts.rows : [opts.params || {}];
  const results = [];
  for (let i = 0; i < rows.length; i++) {
    if (policy.paused) { results.push({ row: i, ok: false, error: "agent_paused" }); break; }
    const res = await replayOnce(skill, { ...(opts.params || {}), ...rows[i] });
    results.push({ row: i, ok: res.ok, healed: res.healed, failedAt: res.failedAt, error: res.ok ? undefined : (res.step && res.failedAt !== undefined ? `step ${res.failedAt} (${res.step.type})` : undefined) });
    await skills.save(skill);                 // persist any self-healed selectors
    const counted = await skills.recordRun(name, res.ok);
    skill.cleanStreak = counted.cleanStreak;  // keep the in-memory copy current for the next row
    skill.runs = counted.runs;
    if (!res.ok && !opts.continueOnError) break;
  }
  const updated = await skills.get(name);
  const ok = results.length === rows.length && results.every(r => r.ok);
  const healed = results.reduce((n, r) => n + (r.healed || 0), 0);
  await logEvent({ phase: "skill_run", skill: name, ok, rows: rows.length, healed, level: LEVEL_NAME[updated.level] });
  const single = rows.length === 1 ? results[0] : null;
  reply(ws, reqId, {
    ok, healed, level: LEVEL_NAME[updated.level], cleanStreak: updated.cleanStreak,
    ...(single ? { failedAt: single.failedAt } : { rows: rows.length, done: results.filter(r => r.ok).length, results })
  });
}

// Ref-based actions arrive without the element's name, so the destructive gate
// could not see that "e7" is a "Delete account" button. Look the name up first.
const NAMED_ACTS = ["click", "type", "mouse_click", "drag", "upload", "set_value", "drop_files"];
const isRef = (v) => typeof v === "string" && /^(f\d+)?e\d+$/.test(v);
async function resolveName(command) {
  if (!extensionWs() || command.name || !NAMED_ACTS.includes(command.type)) return;
  const ref = [command.ref, command.target, command.from].find(isRef);
  const css = [command.target, command.from].find(v => typeof v === "string" && v.startsWith("css:"));
  if (!ref && !css) return;
  const r = await send(ref ? { type: "describe", ref } : { type: "describe_css", selector: css.slice(4) }, nextId++, 5000);
  if (r.ok && r.name) command.name = r.name;
}

async function dispatch(command, ws) {
  const reqId = command.reqId;
  await resolveName(command);
  const verdict = checkCommand(command, policy, ctx);
  await logEvent({ phase: "verdict", command: redact(command), verdict, url: ctx.currentUrl });

  if (!verdict.allow) {
    reply(ws, reqId, { ok: false, blocked: true, reason: verdict.reason });
    return;
  }

  const id = nextId++;

  // Approval gate: a needs-approval command must be granted before it runs.
  if (verdict.needsApproval) {
    await logEvent({ phase: "approval_needed", id, command: redact(command), reason: verdict.reason });
    const decision = await approve(redact(command), verdict, id);
    await logEvent({ phase: "approval_decision", id, approved: decision.approved, via: decision.via });
    if (!decision.approved) {
      reply(ws, reqId, { ok: false, blocked: true, reason: `approval_${decision.via}` });
      return;
    }
  }

  // Dry-run: everything above still happens (check, approval, audit) but we
  // never touch the page - we report what we *would* do.
  if (policy.dryRun) {
    await logEvent({ phase: "dry_run", id, command: redact(command) });
    reply(ws, reqId, { ok: true, dryRun: true, wouldRun: redact(command) });
    return;
  }

  if (!extensionWs()) {
    reply(ws, reqId, { ok: false, reason: "no_extension_connected" });
    return;
  }

  const result = await send(command, id);
  // Remember the agent's tab per browser so it survives an extension reload.
  const chosen = command.type === "use_tab" ? (result.ok ? command.tabId : null)
    : (command.type === "new_tab" || command.type === "window") ? result.tabId : null;
  if (chosen != null && selected()) lastTab.set(selected().id, chosen);
  if (command.type === "close_tab" && result.ok && selected() && lastTab.get(selected().id) === result.closed) lastTab.delete(selected().id);
  await logEvent({ phase: "result", command: redact(command), ok: result.ok, reason: result.reason || null, url: ctx.currentUrl });

  if (result.ok) await auditShot(command, id);

  // Recording: a successful action becomes a durable step on the active skill.
  if (recording.active && recording.name && result.ok) {
    const step = stepFrom(command, result);
    if (step) {
      await skills.appendStep(recording.name, step);
      await logEvent({ phase: "recorded_step", skill: recording.name, step });
    }
  }

  reply(ws, reqId, result);
}

function send(command, id, timeoutMs = 60000) {
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      pending.delete(id);
      resolve({ ok: false, reason: "timeout" });
    }, timeoutMs);
    pending.set(id, { resolve, timer });
    const target = extensionWs();
    if (!target) { clearTimeout(timer); pending.delete(id); resolve({ ok: false, reason: "no_extension_connected" }); return; }
    target.send(JSON.stringify({ ...command, id }));
  });
}

function reply(ws, reqId, obj) {
  try { ws.send(JSON.stringify({ type: "reply", reqId, ...obj })); } catch {}
}
