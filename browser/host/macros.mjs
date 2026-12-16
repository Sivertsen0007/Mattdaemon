// Mattdaemon Browser Agent - macros: office tasks built from primitives.
//
// Each macro is a short, readable sequence of bridge commands (so every step
// is rule-checked and audited). Ground rule: look data up in the terminal,
// use these only for the action in the browser.

import { must } from "./client.mjs";

const sleep = (ms) => new Promise(r => setTimeout(r, ms));

// "A1:B3" etc. Accepts sheet-qualified refs too ("Sheet2!A1").
const RANGE = /^([^!]+!)?\$?[A-Z]{1,3}\$?\d+(:\$?[A-Z]{1,3}\$?\d+)?$/i;

// Tab-separated text -> rows of cells (what Sheets puts on the clipboard).
export function parseTsv(text) {
  const rows = String(text ?? "").replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n");
  return rows.map(r => r.split("\t"));
}

// ---- Google Sheets -----------------------------------------------------------

export const sheet = {
  // Jump to a cell or range through the Name Box.
  async goto(c, range) {
    if (!RANGE.test(range)) throw new Error(`not a cell/range: ${range}`);
    await must(c, { type: "mouse_click", target: "css:#t-name-box" }, "click Name Box");
    await must(c, { type: "key", keys: ["cmd+a"] });
    await must(c, { type: "insert_text", text: range });
    await must(c, { type: "key", keys: ["Enter"] });
    await sleep(250);
    return { ok: true, range };
  },

  // Write a TSV block (or a single value) starting at a cell.
  async write(c, start, text) {
    await sheet.goto(c, start);
    const r = await must(c, { type: "paste", text }, "paste into sheet");
    await sleep(400);
    const rows = parseTsv(text);
    return { ok: true, start, rows: rows.length, cols: Math.max(...rows.map(x => x.length)), handled: r.handled };
  },

  // Read a range: select it and copy, then parse the clipboard TSV.
  async read(c, range) {
    await sheet.goto(c, range);
    const r = await must(c, { type: "copy" }, "copy range");
    await must(c, { type: "key", keys: ["Escape"] });
    return { ok: true, range, rows: parseTsv(r.text) };
  },

  async clear(c, range) {
    await sheet.goto(c, range);
    await must(c, { type: "key", keys: ["Delete"] });
    return { ok: true, cleared: range };
  },

  // Formatting shortcuts on the current selection (or a range).
  async format(c, range, styles) {
    if (range) await sheet.goto(c, range);
    const keys = { bold: "cmd+b", italic: "cmd+i", underline: "cmd+u", strike: "cmd+shift+x" };
    const applied = [];
    for (const s of styles) {
      if (!keys[s]) throw new Error(`unknown style: ${s} (use ${Object.keys(keys).join(", ")})`);
      await must(c, { type: "key", keys: [keys[s]] });
      applied.push(s);
    }
    return { ok: true, range, applied };
  },

  // Type a formula into a cell, e.g. "=SUM(A1:A10)".
  async formula(c, cell, formula) {
    await sheet.goto(c, cell);
    await must(c, { type: "insert_text", text: formula });
    await must(c, { type: "key", keys: ["Enter"] });
    return { ok: true, cell, formula };
  },

  // Menu-driven operations, e.g. ["Insert", "Rows", "Insert 1 row above"].
  async menu(c, path) {
    return menu(c, path);
  }
};

// ---- generic menus -----------------------------------------------------------

// Click through a menu bar path by visible names: top item, then each item in
// the menu that opens. Prefix match, case-insensitive, so "Insert 1 row" works.
export async function menu(c, path) {
  const clicked = [];
  for (let i = 0; i < path.length; i++) {
    const want = path[i].toLowerCase();
    let hit = null;
    for (let attempt = 0; attempt < 10 && !hit; attempt++) {
      const snap = await must(c, { type: "snapshot" });
      const candidates = snap.elements.filter(e => (e.name || "").toLowerCase().startsWith(want));
      const roles = i === 0 ? ["menuitem", "button", "tab"] : ["menuitem", "menuitemcheckbox", "option"];
      hit = candidates.find(e => roles.includes(e.type)) || candidates[0] || null;
      if (!hit) await sleep(150);
    }
    if (!hit) throw new Error(`menu item not found: ${path[i]} (after ${clicked.join(" > ") || "start"})`);
    const isLast = i === path.length - 1;
    // Submenus open on hover; the final item is clicked.
    if (!isLast && hit.expanded === false) await must(c, { type: "hover", target: hit.ref });
    await must(c, { type: "mouse_click", target: hit.ref }, `click "${hit.name}"`);
    clicked.push(hit.name);
    await sleep(200);
  }
  return { ok: true, clicked };
}

// ---- Google Docs ---------------------------------------------------------------

export const doc = {
  // Find & replace all, through the Docs dialog (Cmd+Shift+H).
  async replace(c, find, replacement) {
    await must(c, { type: "key", keys: ["cmd+shift+h"] });
    await sleep(500);
    const findBox = (await must(c, { type: "find", query: "find" })).matches.find(m => m.tag === "input");
    if (!findBox) throw new Error("Find field not found");
    await must(c, { type: "mouse_click", target: findBox.ref });
    await must(c, { type: "key", keys: ["cmd+a"] });
    await must(c, { type: "insert_text", text: find });
    const replBox = (await must(c, { type: "find", query: "replace with" })).matches.find(m => m.tag === "input");
    if (!replBox) throw new Error("Replace field not found");
    await must(c, { type: "mouse_click", target: replBox.ref });
    await must(c, { type: "key", keys: ["cmd+a"] });
    await must(c, { type: "insert_text", text: replacement });
    const all = (await must(c, { type: "find", query: "replace all button" })).matches[0];
    if (!all) throw new Error("Replace all button not found");
    await must(c, { type: "mouse_click", target: all.ref });
    await sleep(300);
    await must(c, { type: "key", keys: ["Escape"] });
    return { ok: true, find, replacement };
  },

  // Type at the cursor (trusted input, so Docs' canvas editor accepts it).
  async type(c, text) {
    await must(c, { type: "insert_text", text });
    return { ok: true, chars: text.length };
  }
};

// ---- login (Chrome's password manager) ------------------------------------------ ------------------------------------------------------------

const USER_FIELD = /e-?mail|user|login|account|phone|identifier/i;
const CODE_FIELD = /code|otp|2fa|two.?factor|verification|one.?time|token|pin/i;
const SUBMIT = /^(sign in|log ?in|login|continue|next|submit|verify|confirm)\b/i;
const TEXTY = ["text", "email", "tel", null, "textbox"];

const fieldsOf = (snap) => ({
  user: snap.elements.find(e => e.tag === "input" && TEXTY.includes(e.type) && USER_FIELD.test(e.name || "")),
  pass: snap.elements.find(e => e.tag === "input" && e.type === "password"),
  code: snap.elements.find(e => e.tag === "input" && e.type !== "password" && CODE_FIELD.test(e.name || "")),
  submit: snap.elements.find(e => (e.tag === "button" || e.type === "submit" || e.type === "button") && SUBMIT.test((e.name || "").trim()))
});

async function pollFor(c, pick, timeoutMs = 10000) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    const snap = await must(c, { type: "snapshot" });
    const hit = pick(fieldsOf(snap), snap);
    if (hit) return hit;
    await sleep(400);
  }
  return null;
}

export const auth = {
  // Is this page a login page, or are we already in? (heuristic, cheap)
  async session(c) {
    const snap = await must(c, { type: "snapshot" });
    const f = fieldsOf(snap);
    const names = snap.elements.map(e => (e.name || "").toLowerCase());
    const signOut = names.some(n => /sign ?out|log ?out|my account|profile/.test(n));
    const signIn = names.some(n => /^(sign ?in|log ?in)\b/.test(n));
    return { ok: true, url: snap.url, loginForm: !!f.pass || !!f.user && signIn, loggedIn: signOut || (!f.pass && !signIn) };
  },

  // Log in with the credentials saved in Chrome's own password manager: click
  // the username (or password) field so Chrome offers the saved login, pick it
  // with the keyboard, then submit. Nothing is stored or seen by the agent.
  // Two-step forms (username -> Next -> password) are handled. If the site then
  // asks for a code (email/SMS/app), it stops and says so: the terminal fetches
  // the code, then `insert <code>` + `key Enter`.
  async login(c, { submit = true } = {}) {
    const steps = [];
    let f = fieldsOf(await must(c, { type: "snapshot" }));
    if (!f.user && !f.pass) return { ok: false, error: "no_login_form" };
    const pickSaved = async (ref) => {
      await must(c, { type: "mouse_click", target: ref }, "focus field");
      await sleep(600);                                  // Chrome's autofill dropdown
      await must(c, { type: "key", keys: ["ArrowDown", "Enter"] }, "choose saved login");
      await sleep(400);
    };
    await pickSaved((f.user || f.pass).ref);
    steps.push("autofill");
    f = fieldsOf(await must(c, { type: "snapshot" }));
    if (f.user && !f.pass && f.submit) {                 // two-step form
      await must(c, { type: "mouse_click", target: f.submit.ref }, "next");
      steps.push(`click ${f.submit.name}`);
      const pass = await pollFor(c, x => x.pass);
      if (!pass) return { ok: false, steps, error: "password_field_never_appeared" };
      const filled = await c.call({ type: "filled", ref: pass.ref });
      if (!filled.filled) { await pickSaved(pass.ref); steps.push("autofill password"); }
      f = fieldsOf(await must(c, { type: "snapshot" }));
    }
    if (f.pass) {
      const filled = await c.call({ type: "filled", ref: f.pass.ref });
      if (!filled.filled) return { ok: false, steps, error: "no_saved_login", hint: "Chrome has no saved password for this site - save it once in Chrome, or use handoff" };
    }
    if (!submit) return { ok: true, steps, submitted: false };
    if (f.submit) {
      await must(c, { type: "mouse_click", target: f.submit.ref }, "submit");
      steps.push(`click ${f.submit.name}`);
    } else {
      await must(c, { type: "key", keys: ["Enter"] });
      steps.push("Enter");
    }
    await c.call({ type: "wait_for", networkIdle: true, timeoutMs: 8000 });
    const code = await pollFor(c, x => x.code, 4000);
    if (code) return { ok: true, steps, needs: "code", codeField: code.ref, hint: "fetch the code (email/SMS/app) in the terminal, then: mclick " + code.ref + " ; insert <code> ; key Enter" };
    return { ok: true, steps };
  }
};

// ---- human handoff ---------------------------------------------------------------

// Hand the browser to the human (CAPTCHA, passkey, SMS on their phone): a Mac
// notification, then wait until a condition shows they're done - or until they
// run `handoff-done`.
export async function handoff(c, message, { untilUrl, untilText, untilGone, timeoutMs = 10 * 60 * 1000 } = {}) {
  // The bridge shows the notification on the Mac and holds the "done" flag, so
  // this works the same when it runs on the VPS.
  await c.request({ type: "handoff", op: "reset" });
  await c.request({ type: "notify", message });
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    if ((await c.request({ type: "handoff", op: "status" })).done) return { ok: true, via: "handoff-done", waitedMs: Date.now() - t0 };
    const cond = untilUrl ? { url: untilUrl } : untilText ? { text: untilText } : untilGone ? { text: untilGone, gone: true } : null;
    if (cond) {
      const r = await c.call({ type: "wait_for", ...cond, timeoutMs: 3000 });
      if (r.ok) return { ok: true, via: "condition", waitedMs: Date.now() - t0 };
    } else {
      await sleep(1000);
    }
  }
  return { ok: false, error: "handoff_timeout" };
}

// ---- forms ------------------------------------------------------------------------

const TEXT_TYPES = new Set([null, "text", "email", "tel", "url", "search", "number", "password", "textbox", "searchbox"]);
const truthy = (v) => /^(true|yes|on|1|x|checked|ja)$/i.test(String(v).trim());

// What kind of control an element is, from its snapshot entry.
export function controlKind(el) {
  const t = el.type ? String(el.type).toLowerCase() : null;
  if (el.tag === "select") return "select";
  if (t === "checkbox" || t === "switch" || t === "radio" || t === "menuitemcheckbox") return "check";
  if (t === "combobox") return "combo";
  if (t === "date" || t === "time" || t === "datetime-local" || t === "month" || t === "week" || t === "range" || t === "color") return "value";
  if (t === "file") return "file";
  if (el.tag === "textarea" || el.tag === "input" && TEXT_TYPES.has(t) || t === "textbox" || t === "searchbox") return "text";
  if (el.tag === "button" || t === "button" || t === "submit") return "button";
  return "text";
}

export const form = {
  // Replace a text field's content with trusted typing.
  async text(c, ref, value) {
    await must(c, { type: "mouse_click", target: ref }, "focus field");
    await must(c, { type: "key", keys: ["cmd+a", "Backspace"] });
    if (String(value) !== "") await must(c, { type: "insert_text", text: String(value) });
    return { ok: true, ref, kind: "text" };
  },

  // Checkbox / radio / switch to the wanted state (clicks only if it differs).
  async check(c, ref, want = true) {
    const snap = await must(c, { type: "snapshot" });
    const el = snap.elements.find(e => e.ref === ref);
    if (!el) throw new Error(`no element ${ref}`);
    const on = !!el.checked;
    if (on !== !!want) await must(c, { type: "mouse_click", target: ref }, "toggle");
    return { ok: true, ref, kind: "check", checked: !!want, changed: on !== !!want };
  },

  // Autocomplete / combobox: type, wait for options, pick the matching one.
  async combo(c, ref, value) {
    await form.text(c, ref, value);
    const want = String(value).toLowerCase();
    for (let i = 0; i < 12; i++) {
      await sleep(250);
      const snap = await must(c, { type: "snapshot" });
      const opts = snap.elements.filter(e => e.type === "option" || e.type === "menuitem");
      const hit = opts.find(o => (o.name || "").toLowerCase() === want) || opts.find(o => (o.name || "").toLowerCase().startsWith(want))
        || opts.find(o => (o.name || "").toLowerCase().includes(want));
      if (hit) {
        await must(c, { type: "mouse_click", target: hit.ref }, `choose "${hit.name}"`);
        return { ok: true, ref, kind: "combo", chose: hit.name };
      }
    }
    await must(c, { type: "key", keys: ["ArrowDown", "Enter"] });   // fall back to the first suggestion
    return { ok: true, ref, kind: "combo", chose: "(first suggestion)" };
  },

  // Fill one control by kind.
  async set(c, el, value) {
    const kind = controlKind(el);
    if (kind === "select" || kind === "value") return { ...(await must(c, { type: "set_value", ref: el.ref, value: String(value) }, `set ${el.name}`)), kind };
    if (kind === "check") return form.check(c, el.ref, truthy(value));
    if (kind === "combo") return form.combo(c, el.ref, value);
    if (kind === "file") return { ...(await must(c, { type: "upload", ref: el.ref, files: [].concat(value) }, `upload ${el.name}`)), kind };
    if (kind === "button") throw new Error(`"${el.name}" is a button, not a field`);
    return form.text(c, el.ref, value);
  }
};

// Fill a whole form by label: { "Email": "a@example.com", "Country": "Denmark",
// "Remember me": true }. Each label is matched to the best field; buttons are
// never clicked here (submit separately, so the destructive gate sees it).
export async function fillForm(c, values) {
  const snap = await must(c, { type: "snapshot" });
  const fields = snap.elements.filter(e => controlKind(e) !== "button");
  const used = new Set();
  const results = [];
  for (const [label, value] of Object.entries(values)) {
    const found = await must(c, { type: "find", query: label, limit: 8 }).catch(() => ({ matches: [] }));
    const el = (found.matches || []).find(m => controlKind(m) !== "button" && !used.has(m.ref) && fields.some(f => f.ref === m.ref));
    if (!el) { results.push({ label, ok: false, error: "no_field" }); continue; }
    used.add(el.ref);
    try {
      const r = await form.set(c, el, value);
      results.push({ label, field: el.name, ref: el.ref, ok: true, kind: r.kind });
    } catch (e) {
      results.push({ label, field: el.name, ref: el.ref, ok: false, error: e.message });
    }
  }
  return { ok: results.every(r => r.ok), filled: results.filter(r => r.ok).length, results };
}

// ---- files and images -------------------------------------------------------------

export const files = {
  // Click a button/link that makes the site start a download; wait for the file.
  async clickDownload(c, ref) {
    const waiting = c.call({ type: "await_download", timeoutMs: 30000 });
    await sleep(100);
    await must(c, { type: "mouse_click", target: ref }, "click download");
    const r = await waiting;
    if (!r.ok) throw Object.assign(new Error(`download failed: ${r.error}`), { reply: r });
    return r;
  },

  // Move an image from the current tab into another tab: download it, then
  // upload it into a file input or drop it onto a drop zone there.
  async moveImage(c, srcRef, toTabId, target) {
    const dl = await must(c, { type: "download", ref: srcRef }, "download image");
    await must(c, { type: "use_tab", tabId: toTabId }, "switch tab");
    const isInput = /^(f\d+)?e\d+$/.test(target) &&
      (await must(c, { type: "snapshot" })).elements.some(e => e.ref === target && e.type === "file");
    const put = isInput
      ? await must(c, { type: "upload", ref: target, files: [dl.path] }, "upload image")
      : await must(c, { type: "drop_files", target, files: [dl.path] }, "drop image");
    return { ok: true, file: dl.path, into: toTabId, via: isInput ? "upload" : "drop", result: put };
  }
};
