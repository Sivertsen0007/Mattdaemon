// Mattdaemon Browser Agent - audit report (M2).
//
// Renders today's append-only audit log into a readable summary and, if the
// VPS web-terminal `term-link` command is available, prints a one-click link
// so the user can see exactly what the agent did.
//
// Usage: node audit-report.mjs [YYYY-MM-DD]

import { readFile, writeFile } from "node:fs/promises";
import { join, dirname, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";

const HERE = dirname(fileURLToPath(import.meta.url));
const OUT = join(HERE, "..", "out");
const day = process.argv[2] || new Date().toISOString().slice(0, 10);

const src = join(OUT, `audit-${day}.jsonl`);
let lines;
try {
  lines = (await readFile(src, "utf8")).trim().split("\n").filter(Boolean).map(JSON.parse);
} catch {
  console.error(`no audit log for ${day} (${src})`);
  process.exit(1);
}

const counts = {};
for (const e of lines) counts[e.phase] = (counts[e.phase] || 0) + 1;

const rows = lines
  .filter(e => ["verdict", "approval_decision", "result", "dry_run", "human", "skill_run", "drift_heal", "shot"].includes(e.phase))
  .map(e => {
    const cmd = typeof e.command === "string" ? e.command
      : e.command ? `${e.command.type} ${e.command.url || e.command.name || e.command.ref || e.command.target || ""}`.trim()
      : e.skill ? `skill ${e.skill}` : "";
    const extra = e.phase === "verdict" ? e.verdict?.reason
      : e.phase === "approval_decision" ? `${e.approved ? "APPROVED" : "DENIED"} via ${e.via}`
      : e.phase === "result" ? (e.ok ? "ok" : `fail:${e.reason || ""}`)
      : e.phase === "human" ? (e.action === "pause" ? "HUMAN TOOK OVER" : "human gave control back")
      : e.phase === "skill_run" ? `${e.ok ? "ok" : "FAILED"} rows=${e.rows ?? 1} healed=${e.healed} level=${e.level}`
      : e.phase === "drift_heal" ? `healed ${e.from} -> ${e.to}`
      : e.phase === "shot" ? e.file
      : "would-run";
    return `  ${e.ts}  [${e.phase}]  ${cmd}  -  ${extra}`;
  });

const report =
`Mattdaemon Browser Agent - audit report  ${day}
${"=".repeat(52)}
events: ${lines.length}   ${Object.entries(counts).map(([k, v]) => `${k}=${v}`).join("  ")}

timeline:
${rows.join("\n")}
`;

const dst = join(OUT, `audit-${day}.txt`);
await writeFile(dst, report);
console.log(report);

// With audit screenshots on, also write an HTML page that shows each action
// next to what the page looked like right after it.
const shots = lines.filter(e => e.phase === "shot");
if (shots.length) {
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  const html = `<!doctype html><meta charset="utf-8"><title>Mattdaemon audit ${day}</title>
<style>:root{--bg:#0e0e10;--fg:#e8e8ec;--mute:#9a9aa3;--line:#2a2a2e;--acc:#3fca7a}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,system-ui,sans-serif;padding:16px}
h1{font-size:18px}h1 span{color:var(--acc)}.step{border-top:1px solid var(--line);padding:12px 0}
.meta{color:var(--mute);font-family:ui-monospace,monospace;font-size:12px}img{max-width:100%;border:1px solid var(--line);border-radius:6px;margin-top:6px}</style>
<h1><span>Mattdaemon</span> audit - ${day} - ${shots.length} actions with screenshots</h1>
${shots.map(e => `<div class="step"><div class="meta">${esc(e.ts)} - #${esc(e.id)} - ${esc(e.command)}</div><img loading="lazy" src="${esc(relative(OUT, e.file))}"></div>`).join("\n")}`;
  const page = join(OUT, `audit-${day}.html`);
  await writeFile(page, html);
  console.log(`screenshots: ${page}`);
}

// Best-effort term-link (only exists on the :3333 VPS web terminal).
const tl = spawnSync("term-link", [dst], { encoding: "utf8" });
if (tl.status === 0 && tl.stdout) console.log(tl.stdout.trim());
else console.log(`report written: ${dst}`);
