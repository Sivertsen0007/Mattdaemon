// Mattdaemon Browser Agent - recorded steps (skill format v2).
//
// While recording, every successful action becomes a step. A step that acted on
// an element keeps a durable LOCATOR (selector + accessible name) instead of the
// throwaway ref, so replay can find the element again - and self-heal by name
// when the selector drifts. Step text can hold {{params}}, so one taught flow
// runs with many inputs (e.g. once per spreadsheet row).
//
//   { v: 2, type: "mouse_click", locator: { selector, name }, args: { clickCount: 1 } }
//   { v: 2, type: "insert_text", locator: null, args: { text: "{{city}}" } }
//
// Pure functions - the bridge does the I/O, tests call these directly.

// Command type -> which field carries the element (null = page-level action).
const TARGET_FIELD = {
  click: "ref", type: "ref", set_value: "ref", select_text: "ref",
  mouse_click: "target", hover: "target",
  navigate: null, new_tab: null, insert_text: null, key: null, paste: null,
  paste_clip: null, wait_for: null, scroll: null, back: null, forward: null
};
export const RECORDABLE = Object.keys(TARGET_FIELD);

const SECRET_PARAM = /\{\{\s*[\w-]*(pass|secret|pin|token|otp|code)[\w-]*\s*\}\}/i;

const OMIT = new Set(["reqId", "id", "ref", "target", "name", "selector"]);

export function stepFrom(command, result = {}) {
  // Synthetic click/type keep the v1 format their content-script replay uses.
  if (command.type === "click" || command.type === "type") {
    const sel = result.selector || command.selector, name = result.name || command.name;
    if (!sel && !name) return null;
    return { type: command.type === "type" ? "type_sel" : "click_sel", selector: sel, name, text: command.text, submit: command.submit };
  }
  if (command.type === "navigate") return { type: "navigate", url: command.url };
  const field = TARGET_FIELD[command.type];
  if (field === undefined) return null;
  // A secret typed while teaching is never stored: the skill asks for it.
  if (command.secret) return { v: 2, type: command.type, locator: null, args: { text: "{{password}}" }, secret: true };
  const args = {};
  for (const [k, v] of Object.entries(command)) if (!OMIT.has(k) && k !== "type" && k !== "secret") args[k] = v;
  let locator = null;
  if (field) {
    const raw = command[field];
    const coords = typeof raw === "string" && /^\s*-?\d+(\.\d+)?\s*,\s*-?\d+(\.\d+)?\s*$/.test(raw);
    if (coords) args[field] = raw;                          // coordinates replay as-is
    else locator = { selector: result.selector || command.selector || null, name: result.name || command.name || null };
    if (locator && !locator.selector && !locator.name) return null;   // nothing durable to replay by
  }
  return { v: 2, type: command.type, locator, args };
}

// {{param}} -> value, in every string arg. Missing params are an error, not
// a silent empty string.
export function applyParams(args, params = {}) {
  const missing = new Set();
  const sub = (v) => typeof v === "string"
    ? v.replace(/\{\{\s*([\w-]+)\s*\}\}/g, (_, k) => (k in params ? String(params[k]) : (missing.add(k), `{{${k}}}`)))
    : Array.isArray(v) ? v.map(sub) : v;
  const out = {};
  for (const [k, v] of Object.entries(args || {})) out[k] = sub(v);
  if (missing.size) throw new Error(`missing params: ${[...missing].join(", ")}`);
  return out;
}

// A step -> what the bridge sends: an optional locate call, then the command
// with the found ref filled into `refField`.
export function planStep(step, params) {
  if (step.v !== 2) {
    // v1 steps (click_sel / type_sel / navigate) resolve inside the content script.
    if (step.type === "navigate") return { command: { type: "navigate", url: applyParams({ u: step.url }, params).u } };
    const a = applyParams({ text: step.text }, params);
    return { command: { type: step.type, selector: step.selector, name: step.name, text: a.text, submit: step.submit } };
  }
  const command = { type: step.type, ...applyParams(step.args, params) };
  // Typing a secret param (password, pin, token...) is marked so it's redacted in the log.
  const usesSecret = Object.values(step.args || {}).some(v => typeof v === "string" && SECRET_PARAM.test(v));
  if (step.secret || usesSecret) command.secret = true;
  if (!step.locator) return { command };
  return {
    locate: { type: "durable_ref", selector: step.locator.selector, name: step.locator.name, text: step.locator.text, weak: step.locator.weak },
    refField: TARGET_FIELD[step.type],
    command
  };
}

// Turn a literal value used while teaching into a {{param}} everywhere it
// appears in the skill's step text.
export function parameterize(skill, literal, param) {
  let count = 0;
  const swap = (v) => {
    if (typeof v !== "string" || !v.includes(literal)) return v;
    count += v.split(literal).length - 1;
    return v.split(literal).join(`{{${param}}}`);
  };
  for (const step of skill.steps) {
    if (step.v === 2) for (const k of Object.keys(step.args || {})) step.args[k] = swap(step.args[k]);
    else { if (step.text) step.text = swap(step.text); if (step.url) step.url = swap(step.url); }
  }
  skill.params = [...new Set([...(skill.params || []), param])];
  return count;
}

// CSV/TSV with a header row -> [{ col: value }]. Handles quoted fields.
export function parseRows(text) {
  const lines = String(text).replace(/\r\n/g, "\n").split("\n").filter(l => l.trim() !== "");
  if (!lines.length) return [];
  const sep = lines[0].includes("\t") ? "\t" : ",";
  const split = (line) => {
    if (sep === "\t") return line.split("\t");
    const out = []; let cur = ""; let q = false;
    for (let i = 0; i < line.length; i++) {
      const ch = line[i];
      if (q) {
        if (ch === '"' && line[i + 1] === '"') { cur += '"'; i++; }
        else if (ch === '"') q = false;
        else cur += ch;
      } else if (ch === '"') q = true;
      else if (ch === ",") { out.push(cur); cur = ""; }
      else cur += ch;
    }
    out.push(cur);
    return out;
  };
  const head = split(lines[0]).map(h => h.trim());
  return lines.slice(1).map(l => Object.fromEntries(split(l).map((v, i) => [head[i] ?? `col${i + 1}`, v])));
}
