// Mattdaemon Browser Agent - terminal CLI (controller).
//
// Sends a single command to the running bridge and prints the result. This is
// how you drive the browser from the terminal app in local mode.
//
// Usage:
//   node cli.mjs navigate https://example.com
//   node cli.mjs snapshot
//   node cli.mjs click e12
//   node cli.mjs type e3 "hello world" --submit
//   node cli.mjs read [e5]
//   node cli.mjs tabs
//   node cli.mjs newtab https://example.com   (opens a NEW tab and targets it)
//   node cli.mjs policy mode=autopilot
//   node cli.mjs pause            (kill switch on)
//   node cli.mjs resume

import { WebSocket } from "ws";
import { readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { resolve as resolvePath, join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { BridgeClient } from "./client.mjs";
import { sheet, menu, doc, auth, handoff, form, fillForm, files } from "./macros.mjs";
import { must } from "./client.mjs";
import { parseRows } from "./steps.mjs";

const URL = process.env.BA_URL || "ws://127.0.0.1:8777";
const OUT_SHOTS = join(dirname(fileURLToPath(import.meta.url)), "..", "out", "shots");
const [, , verb, ...rest] = process.argv;
let shotFile = null;

if (!verb) {
  console.error("usage: node cli.mjs <navigate|newtab|snapshot|click|type|read|tabs|policy|pause|resume> ...");
  process.exit(2);
}

function buildMessage() {
  const reqId = "c" + Date.now();
  switch (verb) {
    case "navigate": return { type: "command", command: { type: "navigate", url: rest[0], reqId } };
    case "snapshot": return { type: "command", command: { type: "snapshot", reqId } };
    case "click":    return { type: "command", command: { type: "click", ref: rest[0], reqId } };
    case "read": {
      // read [ref]   or   read --offset N [--limit M]  (paged page text)
      const oi = rest.indexOf("--offset"), li = rest.indexOf("--limit");
      if (oi >= 0 || li >= 0) {
        return { type: "command", command: { type: "read_page", offset: oi >= 0 ? Number(rest[oi + 1]) : 0, limit: li >= 0 ? Number(rest[li + 1]) : 20000, reqId } };
      }
      return { type: "command", command: { type: "read", ref: rest[0] || undefined, reqId } };
    }
    // ---- perception
    case "find":     return { type: "command", command: { type: "find", query: rest.join(" "), reqId } };            // find save button
    case "tables":   return { type: "command", command: { type: "tables", index: rest[0] !== undefined ? Number(rest[0]) : undefined, reqId } };
    case "wait": {
      // wait text "Saved" | wait gone "Loading" | wait sel ".row" | wait ref e5 | wait url /done | wait idle   [--timeout ms]
      const ti = rest.indexOf("--timeout");
      const timeoutMs = ti >= 0 ? Number(rest[ti + 1]) : undefined;
      const [kind, ...v] = rest.filter((a, i) => ti < 0 || (i !== ti && i !== ti + 1));
      const value = v.join(" ");
      const c = { type: "wait_for", timeoutMs, reqId };
      if (kind === "text") c.text = value;
      else if (kind === "gone") { c.text = value; c.gone = true; }
      else if (kind === "sel") c.selector = value;
      else if (kind === "sel-gone") { c.selector = value; c.gone = true; }
      else if (kind === "ref") c.ref = value;
      else if (kind === "url") c.url = value;
      else if (kind === "idle") c.networkIdle = true;
      else { console.error("wait text|gone|sel|sel-gone|ref|url|idle <value>"); process.exit(2); }
      return { type: "command", command: c };
    }
    case "assert": {
      // assert text "Order saved"   |   assert value e3 "Bangkok"
      if (rest[0] === "value") return { type: "command", command: { type: "assert", ref: rest[1], value: rest.slice(2).join(" "), reqId } };
      return { type: "command", command: { type: "assert", text: rest.slice(rest[0] === "text" ? 1 : 0).join(" "), reqId } };
    }
    case "console":  return { type: "command", command: { type: "console", pattern: rest.find(a => !a.startsWith("--")), clear: rest.includes("--clear"), reqId } };
    case "network":  return { type: "command", command: { type: "network", pattern: rest.find(a => !a.startsWith("--")), clear: rest.includes("--clear"), reqId } };
    case "newtab":   return { type: "command", command: { type: "new_tab", url: rest[0], reqId } };
    case "paste": {
      // paste "text"  or  paste --file lines.txt  (into the focused element)
      const text = rest[0] === "--file" ? readFileSync(rest[1], "utf8") : rest.join(" ");
      return { type: "command", command: { type: "paste", text, reqId } };
    }
    case "reload-ext": return { type: "command", command: { type: "reload_extension", reqId } };
    case "reload":   return { type: "command", command: { type: "reload_tab", reqId } };
    case "use":      return { type: "command", command: { type: "use_tab", tabId: Number(rest[0]), reqId } };
    case "tabs":     return { type: "command", command: { type: "tabs", reqId } };
    case "handoff-done": return { type: "handoff", op: "done", reqId };              // tell a waiting handoff you're finished
    case "where":    return { type: "command", command: { type: "where", reqId } };            // current tab url/title
    // ---- clipboard
    case "clip": {
      // clip read | clip write "text" [--html "<b>x</b>"] | clip write --file f.tsv
      if (rest[0] === "write") {
        const hi = rest.indexOf("--html"), fi = rest.indexOf("--file");
        const text = fi >= 0 ? readFileSync(rest[fi + 1], "utf8") : rest.slice(1, hi >= 0 ? hi : undefined).join(" ");
        return { type: "command", command: { type: "clip_write", text, html: hi >= 0 ? rest[hi + 1] : undefined, reqId } };
      }
      return { type: "command", command: { type: "clip_read", reqId } };
    }
    case "copy":     return { type: "command", command: { type: "copy", ref: rest[0], reqId } };     // copy [ref]  -> clipboard text
    case "cut":      return { type: "command", command: { type: "cut", ref: rest[0], reqId } };
    case "paste-clip": {
      // paste-clip            (Cmd+V whatever is on the clipboard)
      // paste-clip --file f   (put f on the clipboard, then Cmd+V)
      const fi = rest.indexOf("--file");
      const text = fi >= 0 ? readFileSync(rest[fi + 1], "utf8") : (rest.length ? rest.join(" ") : undefined);
      return { type: "command", command: { type: "paste_clip", text, reqId } };
    }
    case "select":   return { type: "command", command: { type: "select_text", ref: rest[0], reqId } };
    // ---- which browser / window
    case "browsers":    return { type: "list_browsers", reqId };                       // every connected browser
    case "use-browser": return { type: "use_browser", key: rest[0], reqId };           // use-browser Brave | work | auto
    case "name-browser": return { type: "command", command: { type: "set_label", label: rest.join(" "), reqId } };  // label the selected browser
    case "dedicate":    return { type: "command", command: { type: "dedicate", on: rest[0] !== "off", reqId } };     // dedicate [off]: the browser's current window
    // ---- trusted input (CDP). Targets are refs (e12) or viewport x,y (120,340).
    case "key":      return { type: "command", command: { type: "key", keys: rest, reqId } };          // key cmd+a Backspace Enter
    case "insert": {
      // insert <text>   |   insert --secret <password>   (typed, but blanked in the audit log)
      const secret = rest[0] === "--secret";
      return { type: "command", command: { type: "insert_text", text: rest.slice(secret ? 1 : 0).join(" "), ...(secret ? { secret: true } : {}), reqId } };
    }
    case "watch":      return { type: "watch", on: true, name: rest[0], reqId };     // watch [skill-name]: record what YOU do in the browser
    case "watch-stop": return { type: "watch", on: false, reqId };                   // stop + show what was recorded
    case "mclick": {
      const clickCount = rest.includes("--double") ? 2 : 1;
      const button = rest.includes("--right") ? "right" : "left";
      return { type: "command", command: { type: "mouse_click", target: rest[0], clickCount, button, reqId } };
    }
    case "hover":    return { type: "command", command: { type: "hover", target: rest[0], reqId } };
    case "drag":     return { type: "command", command: { type: "drag", from: rest[0], to: rest[1], reqId } };
    case "scroll": {
      // scroll <dy> [dx] [--at e5|x,y]
      const at = rest.indexOf("--at");
      const target = at >= 0 ? rest[at + 1] : undefined;
      const nums = rest.filter((a, i) => at < 0 || (i !== at && i !== at + 1)).map(Number);
      return { type: "command", command: { type: "scroll", dy: nums[0] || 0, dx: nums[1] || 0, target, reqId } };
    }
    case "scroll-to": return { type: "command", command: { type: "scroll_to", ref: rest[0], reqId } };
    case "shot": {
      // shot [file.png] [--full] [--ref e5] [--labels]
      const ri = rest.indexOf("--ref");
      shotFile = rest.find((a, i) => a.endsWith(".png") && (ri < 0 || i !== ri + 1));
      return { type: "command", command: { type: "screenshot", full: rest.includes("--full"), labels: rest.includes("--labels"), ref: ri >= 0 ? rest[ri + 1] : undefined, reqId } };
    }
    case "dialog":   return { type: "command", command: { type: "dialog", action: rest[0] || "status", text: rest[1], reqId } };  // dialog accept|dismiss|status [text]
    case "upload":   return { type: "command", command: { type: "upload", ref: rest[0], files: rest.slice(1).map(f => resolvePath(f)), reqId } };
    // ---- files: downloads land in ~/Downloads/Mattdaemon/
    case "download": {
      // download <url|ref> [--name file.ext]
      const ni = rest.indexOf("--name");
      const target = rest[0];
      const isUrl = /^https?:/i.test(target || "");
      return { type: "command", command: { type: "download", url: isUrl ? target : undefined, ref: isUrl ? undefined : target, name: ni >= 0 ? rest[ni + 1] : undefined, reqId } };
    }
    case "save-image": return { type: "command", command: { type: "download", ref: rest[0], name: rest[1], reqId } };
    case "drop":     return { type: "command", command: { type: "drop_files", target: rest[0], files: rest.slice(1).map(f => resolvePath(f)), reqId } };  // drop <ref|x,y> <files...>
    case "pdf": {
      shotFile = rest.find(a => a.endsWith(".pdf"));
      return { type: "command", command: { type: "pdf", landscape: rest.includes("--landscape"), reqId } };
    }
    case "detach":   return { type: "command", command: { type: "detach", reqId } };
    case "type": {
      const submit = rest.includes("--submit");
      const text = rest.slice(1).filter(a => a !== "--submit").join(" ");
      return { type: "command", command: { type: "type", ref: rest[0], text, submit, reqId } };
    }
    case "policy": {
      const patch = {};
      // "true"/"false"/numbers become real values ("false" must not be truthy)
      for (const kv of rest) {
        const [k, v] = kv.split("=");
        patch[k] = v === "true" ? true : v === "false" ? false : v !== "" && !isNaN(Number(v)) ? Number(v) : v;
      }
      return { type: "policy", reqId, patch };
    }
    case "pause":  return { type: "policy", reqId, patch: { paused: true } };
    case "resume": return { type: "policy", reqId, patch: { paused: false } };
    case "get-policy": return { type: "get_policy", reqId };
    case "record":   return { type: "record", reqId, on: true, name: rest[0] };     // start recording into skill <name>
    case "record-stop": return { type: "record", reqId, on: false };
    case "skills":   return { type: "list_skills", reqId };                          // list skills + levels
    case "replay": {
      // replay <name> [--param city=Bangkok ...] [--rows file.csv] [--continue]
      const params = {};
      rest.forEach((a, i) => { if (a === "--param") { const kv = rest[i + 1]; const j = kv.indexOf("="); params[kv.slice(0, j)] = kv.slice(j + 1); } });
      const ri = rest.indexOf("--rows");
      const rows = ri >= 0 ? parseRows(readFileSync(rest[ri + 1], "utf8")) : undefined;
      return { type: "run_skill", reqId, name: rest[0], params, rows, continueOnError: rest.includes("--continue") };
    }
    case "skill-param": return { type: "skill_param", reqId, name: rest[0], literal: rest[1], param: rest[2] };  // skill-param <skill> "Bangkok" city
    case "skill-risk":  return { type: "skill_risk", reqId, name: rest[0], risk: rest[1] };                      // skill-risk <skill> read|write|money
    case "audit-shots": return { type: "policy", reqId, patch: { auditShots: rest[0] !== "off" } };              // audit-shots on|off
    // ---- tabs / windows
    case "back":     return { type: "command", command: { type: "back", reqId } };
    case "forward":  return { type: "command", command: { type: "forward", reqId } };
    case "stop":     return { type: "command", command: { type: "stop", reqId } };
    case "close-tab": return { type: "command", command: { type: "close_tab", tabId: rest[0] && !rest[0].startsWith("--") ? Number(rest[0]) : undefined, force: rest.includes("--force"), reqId } };
    case "window": {
      // window new [url] [--dedicate] [--focus]   |   window size <w> <h>   |   window max|min|normal
      if (rest[0] === "new") return { type: "command", command: { type: "window", op: "new", url: rest[1] && !rest[1].startsWith("--") ? rest[1] : undefined, dedicate: rest.includes("--dedicate"), focus: rest.includes("--focus"), reqId } };
      if (rest[0] === "size") return { type: "command", command: { type: "window", op: "size", width: Number(rest[1]), height: Number(rest[2]), reqId } };
      const state = { max: "maximized", min: "minimized", normal: "normal" }[rest[0]];
      return { type: "command", command: { type: "window", op: "state", state, reqId } };
    }
    default:
      console.error("unknown verb:", verb);
      process.exit(2);
  }
}

// Multi-step macros run over one connection; everything else is one command.
const MACROS = {
  // sheet goto A1 | sheet write B1 --file x.tsv | sheet write B1 "value" | sheet read A1:B10
  // sheet clear A1:B10 | sheet format A1:B1 bold italic | sheet formula C1 "=SUM(A:A)" | sheet menu Insert Rows ...
  async sheet(c, [op, ...a]) {
    if (op === "goto") return sheet.goto(c, a[0]);
    if (op === "write") return sheet.write(c, a[0], a[1] === "--file" ? readFileSync(a[2], "utf8") : a.slice(1).join(" "));
    if (op === "read") return sheet.read(c, a[0]);
    if (op === "clear") return sheet.clear(c, a[0]);
    if (op === "format") return sheet.format(c, a[0], a.slice(1));
    if (op === "formula") return sheet.formula(c, a[0], a.slice(1).join(" "));
    if (op === "menu") return sheet.menu(c, a);
    throw new Error("sheet goto|write|read|clear|format|formula|menu ...");
  },
  // menu File "Make a copy"   (click through any app's menu bar by name)
  async menu(c, path) { return menu(c, path); },
  // doc replace "old" "new" | doc type "text"
  async doc(c, [op, ...a]) {
    if (op === "replace") return doc.replace(c, a[0], a[1]);
    if (op === "type") return doc.type(c, a.join(" "));
    throw new Error("doc replace|type ...");
  },
  // fill-form "Email=a@example.com" "Country=Denmark" "Remember me=yes"   or   fill-form --file form.json
  async "fill-form"(c, a) {
    const values = a[0] === "--file" ? JSON.parse(readFileSync(a[1], "utf8"))
      : Object.fromEntries(a.map(kv => { const i = kv.indexOf("="); return [kv.slice(0, i), kv.slice(i + 1)]; }));
    return fillForm(c, values);
  },
  // check e4 [on|off] | choose e7 "Denmark" (native select) | combo e9 "Bangk" (autocomplete) | set e3 2026-11-01 (date etc.)
  async check(c, [ref, v]) { return form.check(c, ref, v === undefined || v === "on"); },
  async choose(c, [ref, ...v]) { return must(c, { type: "set_value", ref, value: v.join(" ") }); },
  async combo(c, [ref, ...v]) { return form.combo(c, ref, v.join(" ")); },
  async set(c, [ref, ...v]) { return must(c, { type: "set_value", ref, value: v.join(" ") }); },
  // click-download <ref>   (click something that starts a download; returns the saved file)
  async "click-download"(c, [ref]) { return files.clickDownload(c, ref); },
  // move-image <srcRef> <toTabId> <targetRef|x,y>   (image from this tab into an upload field / drop zone in another)
  async "move-image"(c, [src, tab, target]) { return files.moveImage(c, src, Number(tab), target); },
  // login [--no-submit]   (uses the login saved in Chrome's password manager)
  async login(c, a) { return auth.login(c, { submit: !a.includes("--no-submit") }); },
  async session(c) { return auth.session(c); },
  // handoff "Solve the CAPTCHA" [--until-url /home | --until-text Welcome | --until-gone Verify] [--timeout 600]
  async handoff(c, a) {
    const flags = new Set(["--until-url", "--until-text", "--until-gone", "--timeout"]);
    const opt = (k) => { const i = a.indexOf(k); return i >= 0 ? a[i + 1] : undefined; };
    const msg = a.filter((x, i) => !flags.has(x) && !flags.has(a[i - 1])).join(" ") || "Your turn in the browser";
    return handoff(c, msg, {
      untilUrl: opt("--until-url"), untilText: opt("--until-text"), untilGone: opt("--until-gone"),
      timeoutMs: opt("--timeout") ? Number(opt("--timeout")) * 1000 : undefined
    });
  }
};

if (MACROS[verb]) {
  const c = await new BridgeClient(URL).open().catch((e) => { console.error("bridge connection failed:", e.message); process.exit(1); });
  try {
    const r = await MACROS[verb](c, rest);
    console.log(JSON.stringify(r, null, 2));
    c.close();
    process.exit(r.ok === false ? 1 : 0);
  } catch (e) {
    console.log(JSON.stringify({ ok: false, error: e.message, step: e.reply }, null, 2));
    c.close();
    process.exit(1);
  }
}

const msg = buildMessage();
const ws = new WebSocket(URL);
const timeout = setTimeout(() => { console.error("timeout talking to bridge"); process.exit(1); }, Number(process.env.BA_TIMEOUT_MS || 120000));

ws.on("open", () => ws.send(JSON.stringify(msg)));
ws.on("message", (raw) => {
  clearTimeout(timeout);
  const r = JSON.parse(raw.toString());
  // Screenshots come back as a data URL: write the PNG, print the path instead.
  if (r.dataUrl) {
    const ext = r.dataUrl.startsWith("data:application/pdf") ? "pdf" : "png";
    const file = resolvePath(shotFile || join(OUT_SHOTS, `${ext === "pdf" ? "page" : "shot"}-${Date.now()}.${ext}`));
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, Buffer.from(r.dataUrl.split(",")[1], "base64"));
    delete r.dataUrl;
    r.file = file;
  }
  console.log(JSON.stringify(r, null, 2));
  ws.close();
  process.exit(r.ok === false ? 1 : 0);
});
ws.on("error", (e) => { console.error("bridge connection failed:", e.message); process.exit(1); });
