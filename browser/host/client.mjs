// Mattdaemon Browser Agent - bridge client for multi-step work.
//
// The CLI sends one command per process; macros (sheet goto, menu, fill-form,
// ...) need several commands in a row. This keeps one controller socket open
// and matches replies by reqId. Every command still goes through the bridge,
// so rules, approvals and audit apply to each step.

import { WebSocket } from "ws";

export class BridgeClient {
  constructor(url = process.env.BA_URL || "ws://127.0.0.1:8777") {
    this.url = url;
    this.waiting = new Map();
    this.seq = 0;
  }

  async open() {
    this.ws = new WebSocket(this.url);
    await new Promise((resolve, reject) => {
      this.ws.once("open", resolve);
      this.ws.once("error", reject);
    });
    this.ws.on("message", (raw) => {
      const r = JSON.parse(raw.toString());
      const w = this.waiting.get(r.reqId);
      if (w) { this.waiting.delete(r.reqId); w(r); }
    });
    return this;
  }

  // Raw controller message (policy, list_browsers, ...).
  request(msg, timeoutMs = 120000) {
    const reqId = `m${Date.now().toString(36)}${++this.seq}`;
    return new Promise((resolve) => {
      const t = setTimeout(() => { this.waiting.delete(reqId); resolve({ ok: false, reason: "timeout" }); }, timeoutMs);
      this.waiting.set(reqId, (r) => { clearTimeout(t); resolve(r); });
      this.ws.send(JSON.stringify({ ...msg, reqId }));
    });
  }

  // A browser command, e.g. call({ type: "key", keys: ["Enter"] }).
  call(command, timeoutMs) {
    const reqId = `m${Date.now().toString(36)}${++this.seq}`;
    return new Promise((resolve) => {
      const t = setTimeout(() => { this.waiting.delete(reqId); resolve({ ok: false, reason: "timeout" }); }, timeoutMs || 120000);
      this.waiting.set(reqId, (r) => { clearTimeout(t); resolve(r); });
      this.ws.send(JSON.stringify({ type: "command", command: { ...command, reqId } }));
    });
  }

  close() { try { this.ws.close(); } catch {} }
}

// Throws with the failing step's reply so a macro stops at the first problem.
export async function must(client, command, what) {
  const r = await client.call(command);
  if (r.ok === false) {
    const e = new Error(`${what || command.type} failed: ${r.reason || r.error || "unknown"}`);
    e.reply = r;
    throw e;
  }
  return r;
}
