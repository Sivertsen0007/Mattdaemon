// Mattdaemon Browser Agent - find an element from a plain description.
//
// "the save button", "email field", "Next link in the dialog" -> best refs from
// a snapshot, without the model reading every element. Pure function over the
// snapshot payload, so tests run it in a vm.

const FIND_KINDS = {
  button: ["button", "submit", "reset"],
  link: ["a", "link"],
  field: ["input", "textarea", "textbox", "searchbox", "combobox", "text", "email", "password", "search", "tel", "url", "number"],
  box: ["input", "textarea", "textbox", "searchbox", "checkbox"],
  input: ["input", "textarea", "textbox"],
  checkbox: ["checkbox", "switch"],
  toggle: ["checkbox", "switch"],
  radio: ["radio"],
  dropdown: ["select", "combobox", "listbox"],
  select: ["select", "combobox"],
  menu: ["menuitem", "menuitemcheckbox"],
  tab: ["tab"],
  option: ["option"],
  upload: ["file"],
  file: ["file"]
};
const FIND_STOP = new Set(["the", "a", "an", "in", "on", "of", "to", "for", "with", "and", "at", "click", "press", "my", "this", "that"]);

function findMatches(elements, query, limit = 5) {
  const q = String(query).toLowerCase().trim();
  const tokens = q.split(/[^\p{L}\p{N}]+/u).filter(t => t && !FIND_STOP.has(t));
  const kinds = tokens.filter(t => FIND_KINDS[t]);
  const words = tokens.filter(t => !FIND_KINDS[t]);
  const scored = [];
  for (const el of elements) {
    const name = (el.name || "").toLowerCase();
    const kindOf = [el.tag, el.type].filter(Boolean).map(String).map(s => s.toLowerCase());
    let wordScore = 0;
    if (name && name === q) wordScore += 20;
    if (words.length && name === words.join(" ")) wordScore += 12;
    for (const w of words) {
      if (!name) continue;
      if (new RegExp(`(^|[^\\p{L}\\p{N}])${w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`, "u").test(name)) wordScore += 4;
      else if (name.includes(w)) wordScore += 2;
    }
    if (words.length && wordScore === 0) continue;     // kind alone isn't a match when words were given
    let score = wordScore;
    for (const k of kinds) {
      if (FIND_KINDS[k].some(kind => kindOf.includes(kind))) score += 3;
    }
    if (el.disabled) score -= 1;
    if (score > 0) scored.push({ score, el });
  }
  scored.sort((a, b) => b.score - a.score);
  return scored.slice(0, limit).map(({ score, el }) => ({ ...el, score }));
}

self.findMatches = findMatches;
