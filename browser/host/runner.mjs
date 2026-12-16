// Mattdaemon Browser Agent - skill runner (M3).
//
// Replays a recorded skill step by step via an injected `exec` function, so the
// same logic works against the live bridge (real Chrome) and against a mock in
// tests. `exec(step)` resolves to:
//   { ok, matchedBy: "selector" | "name" | null, selector }
//
// Drift self-heal: if a step's stored selector no longer matches but the page
// still has an element with the same accessible name, the content script finds
// it by name and returns the NEW selector. The runner writes that back into the
// step - the skill quietly repairs itself. If even the name match fails, the
// run stops and is reported not-ok (which demotes the skill in the store).

export async function replaySkill(skill, exec, opts = {}) {
  const onDrift = opts.onDrift || (() => {});
  let healed = 0;
  const timings = [];

  for (let i = 0; i < skill.steps.length; i++) {
    const step = skill.steps[i];
    const t0 = opts.now ? opts.now() : 0;
    const res = await exec(step);
    timings.push((opts.now ? opts.now() : 0) - t0);

    if (!res || res.ok === false) {
      return { ok: false, failedAt: i, step, healed, timings };
    }
    // v2 steps keep their selector in step.locator; v1 steps on the step.
    const holder = step.v === 2 ? step.locator : step;
    if (holder && res.matchedBy === "name" && res.selector && res.selector !== holder.selector) {
      onDrift({ index: i, from: holder.selector, to: res.selector });
      holder.selector = res.selector; // self-heal (caller saves the skill)
      healed += 1;
    }
  }
  return { ok: true, steps: skill.steps.length, healed, timings };
}
