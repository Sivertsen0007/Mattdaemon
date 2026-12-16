#!/usr/bin/env node
// Mattdaemon Browser Agent - MCP server (stdio).
//
// Lets any MCP client (Codex, Claude Code, ...) drive the browser through the
// running bridge. Every call is an ordinary bridge command, so the bridge's
// rules, approvals, kill switch and audit log apply exactly as they do to the
// CLI. This server never changes policy: an agent must not be able to widen
// its own permissions or lift a pause the human set.
//
// Register in Codex:
//   codex mcp add mattdaemon-browser -- node <this file>
// Needs the bridge running (`npm run bridge`) and the extension connected.
//
// No SDK dependency on purpose: MCP over stdio is newline-delimited JSON-RPC,
// and the surface we need (initialize, tools/list, tools/call) is small.

import { createInterface } from "node:readline";
import { spawn } from "node:child_process";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { BridgeClient } from "./client.mjs";

const HERE = dirname(fileURLToPath(import.meta.url));
const CLI = join(HERE, "cli.mjs");
const URL = process.env.BA_URL || "ws://127.0.0.1:8777";
const NAME = "mattdaemon-browser";
const VERSION = "0.1.0";

// CLI verbs browser_cli refuses. Policy belongs to the human (the same rule
// the VPS remote door enforces); reload-ext once sent the agent into the
// user's own tab, so it stays a human action too.
const CLI_BLOCKED = new Set([
  "policy", "resume", "audit-shots", "skill-risk", "reload-ext",
  "dedicate", "name-browser", "use-browser", "watch", "watch-stop",
]);

// ---------- bridge connection (one socket, reopened when it drops)

let client = null;
async function bridge() {
  if (client && client.ws && client.ws.readyState === 1) return client;
  try {
    client = await new BridgeClient(URL).open();
    client.ws.on("close", () => { client = null; });
    return client;
  } catch (e) {
    client = null;
    throw new Error(`Mattdaemon Browser Agent bridge is not reachable at ${URL} (${e.message}). `
      + "Start it with `npm run bridge` in shared/browser-agent and make sure the extension is connected.");
  }
}

async function cmd(command, timeoutMs) {
  const c = await bridge();
  return c.call(command, timeoutMs);
}
async function raw(msg, timeoutMs) {
  const c = await bridge();
  return c.request(msg, timeoutMs);
}

// ---------- tools

const S = (props = {}, required = []) => ({ type: "object", properties: props, required, additionalProperties: false });
const str = (d) => ({ type: "string", description: d });
const num = (d) => ({ type: "number", description: d });
const bool = (d) => ({ type: "boolean", description: d });
const REF = str("Element ref from browser_snapshot/browser_find (e.g. e12)");
const TARGET = str("Element ref (e12) or viewport coordinates \"x,y\" (120,340)");

const TOOLS = [
  { name: "browser_where", description: "Show the agent's current tab (url, title, tab id). Run this first, and again after anything unexpected - never act before you know which tab you are in.",
    inputSchema: S(), run: () => cmd({ type: "where" }) },
  { name: "browser_tabs", description: "List the tabs the agent can see.",
    inputSchema: S(), run: () => cmd({ type: "tabs" }) },
  { name: "browser_use_tab", description: "Switch the agent to an existing tab by id (from browser_tabs).",
    inputSchema: S({ tab_id: num("Tab id") }, ["tab_id"]), run: (a) => cmd({ type: "use_tab", tabId: a.tab_id }) },
  { name: "browser_navigate", description: "Open a URL in the agent's tab, or in a new tab when new_tab is true (prefer new_tab when you have no tab of your own yet).",
    inputSchema: S({ url: str("Full URL"), new_tab: bool("Open in a new tab and target it") }, ["url"]),
    run: (a) => cmd(a.new_tab ? { type: "new_tab", url: a.url } : { type: "navigate", url: a.url }) },
  { name: "browser_back", description: "Go back in the agent's tab.", inputSchema: S(), run: () => cmd({ type: "back" }) },
  { name: "browser_forward", description: "Go forward in the agent's tab.", inputSchema: S(), run: () => cmd({ type: "forward" }) },
  { name: "browser_reload", description: "Reload the agent's tab.", inputSchema: S(), run: () => cmd({ type: "reload_tab" }) },
  { name: "browser_close_tab", description: "Close the agent's tab, or the given tab id.",
    inputSchema: S({ tab_id: num("Tab id (default: the agent's tab)") }), run: (a) => cmd({ type: "close_tab", tabId: a.tab_id }) },

  { name: "browser_snapshot", description: "Accessibility snapshot of the page with element refs (e1, e2, ...) to use in click/type/read.",
    inputSchema: S(), run: () => cmd({ type: "snapshot" }) },
  { name: "browser_find", description: "Find elements by a plain-language query (\"save button\", \"email field\"); returns refs.",
    inputSchema: S({ query: str("What to look for") }, ["query"]), run: (a) => cmd({ type: "find", query: a.query }) },
  { name: "browser_read", description: "Read text: one element (ref), or the whole page paged with offset/limit.",
    inputSchema: S({ ref: REF, offset: num("Character offset for page text"), limit: num("Max characters (default 20000)") }),
    run: (a) => (a.offset !== undefined || a.limit !== undefined)
      ? cmd({ type: "read_page", offset: a.offset || 0, limit: a.limit || 20000 })
      : cmd({ type: "read", ref: a.ref }) },
  { name: "browser_tables", description: "Extract the page's tables as rows (all, or one by index).",
    inputSchema: S({ index: num("Table index") }), run: (a) => cmd({ type: "tables", index: a.index }) },
  { name: "browser_screenshot", description: "Screenshot of the agent's tab (viewport, full page, or one element). labels=true draws the refs on it.",
    inputSchema: S({ full: bool("Full page"), ref: REF, labels: bool("Overlay element refs") }),
    run: (a) => cmd({ type: "screenshot", full: !!a.full, labels: !!a.labels, ref: a.ref }) },

  { name: "browser_click", description: "Click an element by ref.",
    inputSchema: S({ ref: REF }, ["ref"]), run: (a) => cmd({ type: "click", ref: a.ref }) },
  { name: "browser_mouse_click", description: "Trusted (CDP) mouse click on a ref or x,y - for widgets that ignore synthetic clicks.",
    inputSchema: S({ target: TARGET, double: bool("Double click"), right: bool("Right click") }, ["target"]),
    run: (a) => cmd({ type: "mouse_click", target: a.target, clickCount: a.double ? 2 : 1, button: a.right ? "right" : "left" }) },
  { name: "browser_hover", description: "Hover a ref or x,y.",
    inputSchema: S({ target: TARGET }, ["target"]), run: (a) => cmd({ type: "hover", target: a.target }) },
  { name: "browser_type", description: "Type text into an element (replaces its value). submit=true presses Enter after.",
    inputSchema: S({ ref: REF, text: str("Text"), submit: bool("Press Enter after") }, ["ref", "text"]),
    run: (a) => cmd({ type: "type", ref: a.ref, text: a.text, submit: !!a.submit }) },
  { name: "browser_insert_text", description: "Type text at the current focus with trusted input. secret=true keeps it out of the audit log (passwords).",
    inputSchema: S({ text: str("Text"), secret: bool("Blank it in the audit log") }, ["text"]),
    run: (a) => cmd({ type: "insert_text", text: a.text, ...(a.secret ? { secret: true } : {}) }) },
  { name: "browser_set_value", description: "Set a form control's value directly: native select option, date, range, etc.",
    inputSchema: S({ ref: REF, value: str("Value") }, ["ref", "value"]), run: (a) => cmd({ type: "set_value", ref: a.ref, value: a.value }) },
  { name: "browser_key", description: "Press keys with trusted input, e.g. [\"cmd+a\", \"Backspace\", \"Enter\"].",
    inputSchema: S({ keys: { type: "array", items: { type: "string" }, description: "Keys/chords in order" } }, ["keys"]),
    run: (a) => cmd({ type: "key", keys: a.keys }) },
  { name: "browser_scroll", description: "Scroll by dy/dx pixels, optionally at a ref or x,y.",
    inputSchema: S({ dy: num("Vertical pixels (+ = down)"), dx: num("Horizontal pixels"), at: TARGET }),
    run: (a) => cmd({ type: "scroll", dy: a.dy || 0, dx: a.dx || 0, target: a.at }) },
  { name: "browser_scroll_to", description: "Scroll an element into view.",
    inputSchema: S({ ref: REF }, ["ref"]), run: (a) => cmd({ type: "scroll_to", ref: a.ref }) },
  { name: "browser_wait", description: "Wait for something: text to appear/disappear, a CSS selector, a ref, a URL fragment, or network idle.",
    inputSchema: S({
      kind: { type: "string", enum: ["text", "gone", "sel", "sel-gone", "ref", "url", "idle"], description: "What to wait for" },
      value: str("Text / selector / ref / url part (not needed for idle)"),
      timeout_ms: num("Timeout in ms"),
    }, ["kind"]),
    run: (a) => {
      const c = { type: "wait_for", timeoutMs: a.timeout_ms };
      const v = a.value || "";
      if (a.kind === "text") c.text = v;
      else if (a.kind === "gone") { c.text = v; c.gone = true; }
      else if (a.kind === "sel") c.selector = v;
      else if (a.kind === "sel-gone") { c.selector = v; c.gone = true; }
      else if (a.kind === "ref") c.ref = v;
      else if (a.kind === "url") c.url = v;
      else c.networkIdle = true;
      return cmd(c, (a.timeout_ms || 30000) + 15000);
    } },
  { name: "browser_dialog", description: "Handle a JS dialog: status, accept (optional prompt text) or dismiss.",
    inputSchema: S({ action: { type: "string", enum: ["status", "accept", "dismiss"] }, text: str("Prompt text when accepting") }),
    run: (a) => cmd({ type: "dialog", action: a.action || "status", text: a.text }) },
  { name: "browser_upload", description: "Attach local files (absolute paths) to a file input ref.",
    inputSchema: S({ ref: REF, files: { type: "array", items: { type: "string" } } }, ["ref", "files"]),
    run: (a) => cmd({ type: "upload", ref: a.ref, files: a.files }) },
  { name: "browser_download", description: "Download a URL or the file behind a ref into ~/Downloads/Mattdaemon/.",
    inputSchema: S({ url: str("URL"), ref: REF, name: str("File name") }),
    run: (a) => cmd({ type: "download", url: a.url, ref: a.url ? undefined : a.ref, name: a.name }) },

  { name: "browser_console", description: "Read the page's console messages (optional regex pattern; clear=true empties the buffer).",
    inputSchema: S({ pattern: str("Regex filter"), clear: bool("Clear after reading") }),
    run: (a) => cmd({ type: "console", pattern: a.pattern, clear: !!a.clear }) },
  { name: "browser_network", description: "Read the page's network requests (optional regex pattern; clear=true empties the buffer).",
    inputSchema: S({ pattern: str("Regex filter"), clear: bool("Clear after reading") }),
    run: (a) => cmd({ type: "network", pattern: a.pattern, clear: !!a.clear }) },

  { name: "browser_browsers", description: "List the connected browsers (read-only; the human chooses which one is used).",
    inputSchema: S(), run: () => raw({ type: "list_browsers" }) },
  { name: "browser_skills", description: "List the recorded browser skills and their trust levels.",
    inputSchema: S(), run: () => raw({ type: "list_skills" }) },
  { name: "browser_pause", description: "Kill switch: pause the browser agent. Only the human can resume.",
    inputSchema: S(), run: () => raw({ type: "policy", patch: { paused: true } }) },

  { name: "browser_cli", description: "Run any other Mattdaemon Browser Agent CLI verb, e.g. [\"fill-form\",\"Email=a@example.com\"], [\"login\"], [\"handoff\",\"Solve the CAPTCHA\",\"--until-url\",\"/home\"], [\"sheet\",\"read\",\"A1:B10\"], [\"replay\",\"my-skill\",\"--param\",\"city=Bangkok\"], [\"menu\",\"File\",\"Make a copy\"], [\"window\",\"new\",\"https://...\"]. Policy verbs are refused.",
    inputSchema: S({ args: { type: "array", items: { type: "string" }, description: "Verb followed by its arguments" } }, ["args"]),
    run: (a) => runCli(a.args) },
];

function runCli(args) {
  const verb = (args && args[0]) || "";
  if (!verb) return Promise.resolve({ ok: false, error: "args must start with a CLI verb" });
  if (CLI_BLOCKED.has(verb)) return Promise.resolve({ ok: false, error: `'${verb}' is the human's to run, not the agent's` });
  return new Promise((resolve) => {
    const p = spawn(process.execPath, [CLI, ...args], { env: { ...process.env, BA_URL: URL } });
    let out = "", err = "";
    p.stdout.on("data", (d) => { out += d; });
    p.stderr.on("data", (d) => { err += d; });
    p.on("close", (code) => {
      try { resolve(JSON.parse(out)); }
      catch { resolve({ ok: code === 0, exitCode: code, stdout: out.trim(), stderr: err.trim() }); }
    });
  });
}

// ---------- MCP plumbing

function toContent(r) {
  const content = [];
  if (r && typeof r.dataUrl === "string") {
    const m = r.dataUrl.match(/^data:([^;]+);base64,(.*)$/);
    if (m && m[1].startsWith("image/")) content.push({ type: "image", mimeType: m[1], data: m[2] });
    r = { ...r, dataUrl: m ? `[${m[1]} attached]` : "[binary omitted]" };
  }
  content.unshift({ type: "text", text: JSON.stringify(r, null, 2) });
  return content;
}

async function handle(msg) {
  const { id, method, params } = msg;
  if (method === "initialize") {
    return { protocolVersion: (params && params.protocolVersion) || "2025-06-18",
      capabilities: { tools: { listChanged: false } },
      serverInfo: { name: NAME, version: VERSION },
      instructions: "Mattdaemon Browser Agent: the user's own Chrome, through their extension and bridge. "
        + "Do lookups in the terminal; use the browser only for actions that need it. "
        + "Start with browser_where, work in your own tab (browser_navigate new_tab=true), never in the user's other tabs. "
        + "Avoid triggering alerts/confirm dialogs. If a step is refused, it was the bridge's rules or the human - do not retry around it." };
  }
  if (method === "ping") return {};
  if (method === "tools/list") {
    return { tools: TOOLS.map(({ name, description, inputSchema }) => ({ name, description, inputSchema })) };
  }
  if (method === "tools/call") {
    const tool = TOOLS.find((t) => t.name === (params && params.name));
    if (!tool) throw Object.assign(new Error(`unknown tool ${params && params.name}`), { code: -32602 });
    try {
      const r = await tool.run((params && params.arguments) || {});
      return { content: toContent(r), isError: !!(r && r.ok === false) };
    } catch (e) {
      return { content: [{ type: "text", text: e.message }], isError: true };
    }
  }
  if (id === undefined) return undefined;          // notifications need no reply
  throw Object.assign(new Error(`method not found: ${method}`), { code: -32601 });
}

function send(obj) { process.stdout.write(JSON.stringify(obj) + "\n"); }

const rl = createInterface({ input: process.stdin });
const inflight = new Set();
rl.on("line", (line) => {
  const p = onLine(line);
  inflight.add(p);
  p.finally(() => inflight.delete(p));
});
async function onLine(line) {
  if (!line.trim()) return;
  let msg;
  try { msg = JSON.parse(line); } catch { return send({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "parse error" } }); }
  try {
    const result = await handle(msg);
    if (msg.id !== undefined && result !== undefined) send({ jsonrpc: "2.0", id: msg.id, result });
  } catch (e) {
    if (msg.id !== undefined) send({ jsonrpc: "2.0", id: msg.id, error: { code: e.code || -32603, message: e.message } });
  }
}
// The client closing stdin ends the server, but only after every call that was
// already in flight has answered.
rl.on("close", async () => {
  await Promise.allSettled([...inflight]);
  if (client) client.close();
  process.exit(0);
});
