// Mattdaemon Browser Agent - audit log.
//
// Append-only JSONL. Every command + verdict + result summary lands here so
// there is a complete record of what the agent did, one click away for the
// user (surfaced via term-link / the board in M2).

import { appendFile, mkdir } from "node:fs/promises";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const OUT_DIR = join(HERE, "..", "out");

function today() {
  return new Date().toISOString().slice(0, 10);
}

export async function logEvent(entry) {
  await mkdir(OUT_DIR, { recursive: true });
  const line = JSON.stringify({ ts: new Date().toISOString(), ...entry }) + "\n";
  await appendFile(join(OUT_DIR, `audit-${today()}.jsonl`), line);
}
