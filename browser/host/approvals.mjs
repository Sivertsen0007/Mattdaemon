// Mattdaemon Browser Agent - approval providers (M2).
//
// When the rules engine says a command needs approval, the bridge asks an
// approver. Providers are swappable via policy.approvalMode:
//
//   "auto"     - approve automatically (used in autopilot / tests). Still logged.
//   "deny"     - reject anything that needs approval (safe default for untrusted).
//   "file"     - write a pending request to out/pending/<id>.json and poll
//                out/decisions/<id>.json for { approved: true|false }. This is
//                the testable, transport-agnostic core.
//   "telegram" - same as "file", but first sends a Telegram card via our
//                existing broker (shared/approvals/request.py) so the decision
//                can be made with one tap on the phone.
//
// The browser agent never needs root - it only needs a yes/no - so we use the
// broker purely as the notify+decide channel, not its privileged executor.

import { mkdir, writeFile, readFile, readdir } from "node:fs/promises";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { spawn } from "node:child_process";

const HERE = dirname(fileURLToPath(import.meta.url));
const OUT = join(HERE, "..", "out");
const PENDING = join(OUT, "pending");
const DECISIONS = join(OUT, "decisions");

const sleep = (ms) => new Promise(r => setTimeout(r, ms));

function describe(command, verdict) {
  const what = command.type === "navigate"
    ? `navigate to ${command.url}`
    : `${command.type} "${command.name || command.ref || ""}"`;
  return `${what}  (${verdict.reason})`;
}

async function pollDecision(id, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  const path = join(DECISIONS, `${id}.json`);
  while (Date.now() < deadline) {
    try {
      const d = JSON.parse(await readFile(path, "utf8"));
      return { approved: !!d.approved, via: d.via || "file", note: d.note };
    } catch { /* not yet */ }
    await sleep(500);
  }
  return { approved: false, via: "timeout" };
}

// Send a Telegram card via the existing broker. Best-effort; failure to notify
// just means the decision must be dropped into out/decisions/ by other means.
function sendTelegramCard(id, summary) {
  return new Promise((resolve) => {
    const p = spawn("python3", [
      join(HERE, "..", "..", "approvals", "request.py"),
      "--action", "browser-agent-action",
      "--summary", summary,
      "--param", `id=${id}`
    ], { stdio: "ignore" });
    p.on("close", () => resolve(true));
    p.on("error", () => resolve(false));
  });
}

export function makeApprover(getPolicy) {
  return async function approve(command, verdict, id) {
    const policy = getPolicy();
    const mode = policy.approvalMode || "auto";
    const summary = describe(command, verdict);

    if (mode === "auto") return { approved: true, via: "auto" };
    if (mode === "deny") return { approved: false, via: "deny" };

    await mkdir(PENDING, { recursive: true });
    await mkdir(DECISIONS, { recursive: true });
    await writeFile(join(PENDING, `${id}.json`),
      JSON.stringify({ id, command, verdict, summary, ts: new Date().toISOString() }, null, 2));

    if (mode === "telegram") await sendTelegramCard(id, summary);

    return pollDecision(id, policy.approvalTimeoutMs || 120000);
  };
}
