// Mattdaemon Browser Agent - skill store (M3, the learn-then-fast core).
//
// A "skill" is a named, recorded sequence of steps. Each step carries a durable
// locator (selector + accessible name) so it can be replayed WITHOUT the model
// in the loop - that's the speed jump. A skill climbs a ladder as it proves
// itself:
//
//   L0 LEARN      just created / still being taught
//   L1 RECORD     has steps, not yet proven
//   L2 REPLAY     >= PROMOTE_AT consecutive clean runs -> fire fast
//   L3 AUTOPILOT  >= AUTOPILOT_AT clean runs -> unattended
//
// A failed (not-ok) run resets the clean streak and demotes back to RECORD, so
// a skill that starts drifting stops being trusted until it re-earns it.

import { mkdir, writeFile, readFile, readdir } from "node:fs/promises";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const DEFAULT_DIR = join(HERE, "..", "skills");

export const LEVEL = { LEARN: 0, RECORD: 1, REPLAY: 2, AUTOPILOT: 3 };
export const LEVEL_NAME = ["LEARN", "RECORD", "REPLAY", "AUTOPILOT"];
const PROMOTE_AT = 3;    // clean runs to reach REPLAY (fast)
const AUTOPILOT_AT = 5;  // clean runs to reach AUTOPILOT

function levelFor(steps, cleanStreak) {
  if (!steps.length) return LEVEL.LEARN;
  if (cleanStreak >= AUTOPILOT_AT) return LEVEL.AUTOPILOT;
  if (cleanStreak >= PROMOTE_AT) return LEVEL.REPLAY;
  return LEVEL.RECORD;
}

export class SkillStore {
  constructor(dir = DEFAULT_DIR) { this.dir = dir; }

  path(name) { return join(this.dir, `${name}.json`); }

  async create(name) {
    const skill = { name, steps: [], cleanStreak: 0, runs: 0, level: LEVEL.LEARN, createdTs: new Date().toISOString() };
    await this.save(skill);
    return skill;
  }

  async get(name) {
    try { return JSON.parse(await readFile(this.path(name), "utf8")); }
    catch { return null; }
  }

  async list() {
    try {
      const files = (await readdir(this.dir)).filter(f => f.endsWith(".json"));
      return Promise.all(files.map(f => this.get(f.replace(".json", ""))));
    } catch { return []; }
  }

  async save(skill) {
    await mkdir(this.dir, { recursive: true });
    skill.level = levelFor(skill.steps, skill.cleanStreak);
    await writeFile(this.path(skill.name), JSON.stringify(skill, null, 2));
    return skill;
  }

  // Append a step captured during a LEARN/recording run.
  async appendStep(name, step) {
    const skill = (await this.get(name)) || (await this.create(name));
    skill.steps.push(step);
    skill.cleanStreak = 0; // editing the recipe un-proves it
    return this.save(skill);
  }

  // Record the outcome of a replay. Clean run -> streak++ (may promote);
  // failed run -> streak reset (demote to RECORD).
  async recordRun(name, ok) {
    const skill = await this.get(name);
    if (!skill) return null;
    skill.runs += 1;
    skill.cleanStreak = ok ? skill.cleanStreak + 1 : 0;
    skill.lastRunTs = new Date().toISOString();
    return this.save(skill);
  }
}
