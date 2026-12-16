// Mattdaemon Browser Agent - content script.
//
// Runs inside the page. Builds a *trimmed* index of interactive elements
// (only what you can click or type into) rather than dumping the whole DOM -
// a smaller payload means faster model turns when the model is in the loop,
// and stable refs are what the skill engine (M3) records for fast replay.

const REFS = new Map(); // ref -> element
let seq = 0;

const INTERACTIVE = [
  "a[href]", "button", "input", "textarea", "select",
  "[role=button]", "[role=link]", "[role=tab]", "[role=menuitem]",
  "[role=checkbox]", "[role=radio]", "[contenteditable=true]", "[onclick]",
  "[draggable=true]", "[ondrop]", "summary",
  "[role=switch]", "[role=combobox]", "[role=option]", "[role=textbox]",
  "[role=searchbox]", "[role=slider]", "[role=spinbutton]", "[role=menuitemcheckbox]",
  "img[alt]:not([alt=''])", "video"
].join(",");

// querySelectorAll that also looks inside open shadow roots (web components,
// Salesforce/Lightning, many design systems hide their inputs there).
function deepAll(selector, root = document) {
  const out = [...root.querySelectorAll(selector)];
  for (const host of root.querySelectorAll("*")) {
    if (host.shadowRoot) out.push(...deepAll(selector, host.shadowRoot));
  }
  return out;
}
function deepOne(selector) {
  return deepAll(selector)[0] || null;
}

function visible(el) {
  const r = el.getBoundingClientRect();
  if (r.width === 0 && r.height === 0) return false;
  const s = getComputedStyle(el);
  return s.visibility !== "hidden" && s.display !== "none" && s.opacity !== "0";
}

// A reasonably durable locator for an element, preferring stable attributes
// over positional paths. Used by the skill engine to replay without a snapshot.
function selectorFor(el) {
  if (el.id && /^[A-Za-z][\w-]*$/.test(el.id)) return `#${el.id}`;
  for (const attr of ["data-testid", "data-test", "name", "aria-label"]) {
    const v = el.getAttribute(attr);
    if (v) return `${el.tagName.toLowerCase()}[${attr}="${CSS.escape(v)}"]`;
  }
  // positional fallback: tag:nth-of-type chain, max 4 deep
  const parts = [];
  let node = el;
  for (let depth = 0; node && node.nodeType === 1 && depth < 4; depth++) {
    const tag = node.tagName.toLowerCase();
    if (node.id && /^[A-Za-z][\w-]*$/.test(node.id)) { parts.unshift(`#${node.id}`); break; }
    const sibs = [...(node.parentNode?.children || [])].filter(c => c.tagName === node.tagName);
    const idx = sibs.indexOf(node) + 1;
    parts.unshift(sibs.length > 1 ? `${tag}:nth-of-type(${idx})` : tag);
    node = node.parentElement;
  }
  return parts.join(" > ");
}

function labelText(el) {
  const by = el.getAttribute("aria-labelledby");
  if (by) {
    const root = el.getRootNode();
    const t = by.split(/\s+/).map(id => (root.getElementById?.(id) || document.getElementById(id))?.innerText || "").join(" ").trim();
    if (t) return t;
  }
  if (el.id) {
    const l = el.getRootNode().querySelector?.(`label[for="${CSS.escape(el.id)}"]`);
    if (l?.innerText.trim()) return l.innerText.trim();
  }
  const wrap = el.closest("label");
  if (wrap && wrap !== el) {
    // The label's own words, without the text of the control inside it
    // (a <select> would otherwise add all its options to the name).
    const copy = wrap.cloneNode(true);
    copy.querySelectorAll("select, textarea, input, button").forEach(n => n.remove());
    const t = copy.textContent.replace(/\s+/g, " ").trim();
    if (t) return t;
  }
  return "";
}

function accName(el) {
  return (
    el.getAttribute("aria-label") ||
    labelText(el) ||
    el.getAttribute("placeholder") ||
    el.getAttribute("name") ||
    el.getAttribute("title") ||
    el.getAttribute("alt") ||
    (el.innerText || el.value || "").trim().slice(0, 120)
  ).trim();
}

function buildIndex() {
  REFS.clear();
  seq = 0;
  const out = [];
  for (const el of deepAll(INTERACTIVE)) {
    if (!visible(el)) continue;
    const ref = "e" + (++seq);
    REFS.set(ref, el);
    out.push({
      ref,
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute("type") || el.getAttribute("role") || null,
      name: accName(el),
      selector: selectorFor(el),
      href: el.getAttribute("href") || undefined,
      ...stateOf(el)
    });
  }
  return { ok: true, url: location.href, title: document.title, count: out.length, elements: out };
}

// Only the states that are set, so the payload stays small.
function stateOf(el) {
  const st = {};
  const aria = (a) => el.getAttribute(a);
  if (el.disabled || aria("aria-disabled") === "true") st.disabled = true;
  if (el.checked || aria("aria-checked") === "true") st.checked = true;
  if (aria("aria-expanded")) st.expanded = aria("aria-expanded") === "true";
  if (el.selected || aria("aria-selected") === "true") st.selected = true;
  if (el.required || aria("aria-required") === "true") st.required = true;
  if (el.shadowRoot === null && el.getRootNode() instanceof ShadowRoot) st.shadow = true;
  const isInput = el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT";
  const valued = isInput && !["password", "checkbox", "radio", "file"].includes(el.type);
  if (valued && el.value) st.value = String(el.value).slice(0, 80);
  if (el.tagName === "SELECT") st.options = [...el.options].slice(0, 30).map(o => o.text.trim());
  return st;
}

function resolve(ref) {
  const el = REFS.get(ref);
  if (!el || !el.isConnected) return null;
  return el;
}

function doClick(ref) {
  const el = resolve(ref);
  if (!el) return { ok: false, error: "stale_ref", ref };
  el.scrollIntoView({ block: "center", inline: "center" });
  el.click();
  // selector + name let the bridge record this as a durable, replayable step
  return { ok: true, ref, name: accName(el), selector: selectorFor(el) };
}

function doType(ref, text, submit) {
  const el = resolve(ref);
  if (!el) return { ok: false, error: "stale_ref", ref };
  el.focus();
  if (el.isContentEditable) {
    el.textContent = text;
  } else {
    el.value = text;
  }
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
  if (submit) {
    el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  }
  return { ok: true, ref, name: accName(el), selector: selectorFor(el) };
}

function doRead(ref) {
  if (ref) {
    const el = resolve(ref);
    if (!el) return { ok: false, error: "stale_ref", ref };
    return { ok: true, text: (el.innerText || el.value || "").trim() };
  }
  return { ok: true, text: (document.body?.innerText || "").trim().slice(0, 20000) };
}

// Paged page text: read --offset N --limit M walks long pages in chunks.
function doReadPage(offset = 0, limit = 20000) {
  const all = (document.body?.innerText || "").trim();
  const text = all.slice(offset, offset + limit);
  const next = offset + limit < all.length ? offset + limit : null;
  return { ok: true, text, offset, total: all.length, next };
}

// Every table (and ARIA grid) as rows of cell text - office work is tables.
function doTables(index) {
  const tables = deepAll("table, [role=grid], [role=table]").filter(visible);
  const toRows = (t) => {
    const rows = t.tagName === "TABLE" ? [...t.rows] : deepAll("[role=row]", t);
    return rows.map(r => [...(r.cells || r.querySelectorAll("[role=cell],[role=gridcell],[role=columnheader],[role=rowheader]"))]
      .map(c => c.innerText.replace(/\s+/g, " ").trim()));
  };
  if (index !== undefined) {
    const t = tables[index];
    if (!t) return { ok: false, error: "no_such_table", count: tables.length };
    return { ok: true, index, rows: toRows(t) };
  }
  return {
    ok: true, count: tables.length,
    tables: tables.map((t, i) => {
      const rows = toRows(t);
      return { index: i, rows: rows.length, cols: rows[0]?.length || 0, head: rows.slice(0, 2), caption: t.caption?.innerText || t.getAttribute("aria-label") || "" };
    })
  };
}

// Waits until a condition holds: text appears/disappears, or a selector/ref
// is present/gone. Polls so it works on any framework.
async function doWaitFor({ text, selector, ref, gone = false, timeoutMs = 15000 }) {
  const t0 = Date.now();
  const present = () => {
    if (text) return (document.body?.innerText || "").includes(text);
    if (selector) { const el = deepOne(selector); return !!el && visible(el); }
    if (ref) { const el = resolve(ref); return !!el && visible(el); }
    return true;
  };
  while (Date.now() - t0 < timeoutMs) {
    if (present() !== gone) return { ok: true, waitedMs: Date.now() - t0 };
    await new Promise(r => setTimeout(r, 150));
  }
  return { ok: false, error: "timeout", waitedMs: Date.now() - t0 };
}

// Verify a step instead of hoping: page text contains X, or a field holds Y.
function doAssert({ text, ref, value }) {
  if (ref) {
    const el = resolve(ref);
    if (!el) return { ok: false, error: "stale_ref", ref };
    const actual = el.value ?? el.innerText;
    return { ok: actual === value, actual, expected: value };
  }
  const found = (document.body?.innerText || "").includes(text);
  return { ok: found, text, found };
}

// This frame's iframes and where they sit, so the service worker can turn a
// child frame's coordinates into top-level viewport coordinates.
function doFrames() {
  return {
    ok: true, url: location.href,
    frames: deepAll("iframe, frame").map(f => {
      const r = f.getBoundingClientRect();
      return { src: f.src, x: r.left + f.clientLeft, y: r.top + f.clientTop, width: r.width, height: r.height };
    })
  };
}

// Durable resolution for skill replay: try the stored selector first; if it no
// longer matches, fall back to the first visible interactive element with the
// same accessible name. Returns which path matched + the element's CURRENT
// selector so the runner can self-heal the recipe.
// The first line of an element's visible text, short - what a person would
// call it ("Anna Jensen", "Save", "Create a post").
function shortText(el) {
  const t = (el?.innerText || el?.textContent || "").trim().split("\n").map(x => x.trim()).find(Boolean) || "";
  return t.slice(0, 60);
}

// weak = the selector is only a position in the page (no id/name/label), so
// trying it first could hit the wrong element; then name and text go first.
function resolveDurable(selector, name, text, weak = false) {
  const bySelector = () => {
    if (!selector) return null;
    try {
      const el = deepOne(selector);
      if (el && visible(el)) return { el, matchedBy: "selector", selector };
    } catch { /* bad selector string */ }
    return null;
  };
  const byName = () => {
    if (!name) return null;
    for (const el of deepAll(INTERACTIVE + "," + WATCH_EXTRA)) {
      if (visible(el) && (accName(el) === name || shortText(el) === name)) return { el, matchedBy: "name", selector: selectorFor(el) };
    }
    return null;
  };
  // Smallest visible element whose own text starts with the recorded text,
  // lifted to its clickable ancestor.
  const byText = () => {
    if (!text) return null;
    let best = null;
    for (const el of deepAll("body *")) {
      if (el.children.length > 3 || !visible(el)) continue;
      const t = shortText(el);
      if (t && t.startsWith(text) && (!best || el.innerText.length < best.innerText.length)) best = el;
    }
    if (!best) return null;
    const target = best.closest(INTERACTIVE + "," + WATCH_EXTRA) || best;
    return { el: target, matchedBy: "name", selector: selectorFor(target) };
  };
  const order = weak ? [byName, byText, bySelector] : [bySelector, byName, byText];
  for (const f of order) { const r = f(); if (r) return r; }
  return { el: null, matchedBy: null, selector };
}

// Replay: turn a recorded locator back into a live ref (self-healing by name
// when the selector drifted), so any ref-based command can run on it.
function doDurableRef(selector, name, text, weak) {
  const r = resolveDurable(selector, name, text, weak);
  if (!r.el) return { ok: false, error: "not_found", matchedBy: null, selector, name };
  for (const [ref, e] of REFS) if (e === r.el) return { ok: true, ref, matchedBy: r.matchedBy, selector: r.selector, name: accName(r.el) };
  const ref = "e" + (++seq);
  REFS.set(ref, r.el);
  return { ok: true, ref, matchedBy: r.matchedBy, selector: r.selector, name: accName(r.el) };
}

function doClickSel(selector, name) {
  const r = resolveDurable(selector, name);
  if (!r.el) return { ok: false, error: "not_found", matchedBy: null };
  r.el.scrollIntoView({ block: "center" });
  r.el.click();
  return { ok: true, matchedBy: r.matchedBy, selector: r.selector };
}

function doTypeSel(selector, name, text, submit) {
  const r = resolveDurable(selector, name);
  if (!r.el) return { ok: false, error: "not_found", matchedBy: null };
  r.el.focus();
  if (r.el.isContentEditable) r.el.textContent = text; else r.el.value = text;
  r.el.dispatchEvent(new Event("input", { bubbles: true }));
  r.el.dispatchEvent(new Event("change", { bubbles: true }));
  if (submit) r.el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
  return { ok: true, matchedBy: r.matchedBy, selector: r.selector };
}

// Paste text into whatever has focus. Canvas-style apps (Google Sheets/Docs)
// ignore synthetic key events but do handle a paste event carrying
// clipboardData, so a newline-separated block fills a column in one go.
// Sheets keeps focus inside a same-origin iframe, so follow it down.
function doPaste(text) {
  let doc = document;
  let el = doc.activeElement;
  while (el && el.tagName === "IFRAME") {
    try { doc = el.contentDocument; el = doc.activeElement; } catch { break; }
  }
  // When the window is in the background, focus falls back to <body>. Google
  // Docs/Sheets take input through a hidden same-origin iframe, so use that.
  if (!el || el === document.body) {
    const sink = document.querySelector("iframe.docs-texteventtarget-iframe");
    const target = sink?.contentDocument?.querySelector("[contenteditable=true]");
    if (target) { target.focus(); el = target; }
  }
  if (!el) return { ok: false, error: "no_focus" };
  const dt = new DataTransfer();
  dt.setData("text/plain", text);
  const ev = new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true });
  el.dispatchEvent(ev);
  return { ok: true, target: el.tagName.toLowerCase(), handled: ev.defaultPrevented, chars: text.length };
}

// Where a ref is on screen, for trusted (CDP) mouse input. Scrolls it into
// view first; x/y are viewport CSS pixels, pageX/pageY document pixels.
function doRect(ref, scroll = true) {
  const el = resolve(ref);
  if (!el) return { ok: false, error: "stale_ref", ref };
  if (scroll) el.scrollIntoView({ block: "center", inline: "center" });
  const r = el.getBoundingClientRect();
  return {
    ok: true, ref, name: accName(el), selector: selectorFor(el),
    x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
    rect: { x: r.left + scrollX, y: r.top + scrollY, width: r.width, height: r.height }
  };
}

// Same as doRect but for a CSS selector (pierces shadow roots) - lets macros
// target well-known app chrome like Google Sheets' Name Box (#t-name-box).
function doRectSel(selector, scroll = true) {
  const el = deepOne(selector);
  if (!el || !visible(el)) return { ok: false, error: "not_found", selector };
  for (const [ref, e] of REFS) if (e === el) return doRect(ref, scroll);
  const ref = "e" + (++seq);
  REFS.set(ref, el);
  return doRect(ref, scroll);
}

// Tag a ref with a unique attribute so CDP can find the same node by selector
// (file uploads). Removed again with unmark.
function doMark(ref) {
  const el = resolve(ref);
  if (!el) return { ok: false, error: "stale_ref", ref };
  const token = "m" + Date.now().toString(36);
  el.setAttribute("data-ba-mark", token);
  return { ok: true, selector: `[data-ba-mark="${token}"]`, name: accName(el) };
}
function doUnmark() {
  for (const el of document.querySelectorAll("[data-ba-mark]")) el.removeAttribute("data-ba-mark");
  return { ok: true };
}

// Numbered boxes over every indexed element, so a screenshot shows which ref
// is which. Rebuilds the index so labels and refs always agree.
function doLabels(on) {
  document.getElementById("__ba_labels")?.remove();
  if (!on) return { ok: true, labels: 0 };
  const idx = buildIndex();
  const layer = document.createElement("div");
  layer.id = "__ba_labels";
  layer.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:2147483647";
  for (const [ref, el] of REFS) {
    const r = el.getBoundingClientRect();
    if (r.bottom < 0 || r.top > innerHeight) continue;
    const box = document.createElement("div");
    box.style.cssText = `position:fixed;left:${r.left}px;top:${r.top}px;width:${r.width}px;height:${r.height}px;outline:2px solid #3fca7a;`;
    const tag = document.createElement("span");
    tag.textContent = ref;
    tag.style.cssText = "position:absolute;left:0;top:-14px;font:bold 11px/14px monospace;background:#3fca7a;color:#0e0e10;padding:0 3px";
    box.appendChild(tag);
    layer.appendChild(box);
  }
  document.documentElement.appendChild(layer);
  return { ok: true, labels: layer.children.length, count: idx.count };
}

// Set a native <select> (by option text or value) or a date/time/range input.
// Uses the prototype's value setter so React/Vue state notices the change.
function doSetValue(ref, value) {
  const el = resolve(ref);
  if (!el) return { ok: false, error: "stale_ref", ref };
  const want = String(value);
  if (el.tagName === "SELECT") {
    const opts = [...el.options];
    const low = want.toLowerCase();
    const opt = opts.find(o => o.text.trim() === want) || opts.find(o => o.value === want)
      || opts.find(o => o.text.trim().toLowerCase() === low) || opts.find(o => o.text.trim().toLowerCase().startsWith(low));
    if (!opt) return { ok: false, error: "no_such_option", options: opts.slice(0, 30).map(o => o.text.trim()) };
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(el, opt.value);
  } else if (el.tagName === "INPUT") {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, want);
  } else {
    return { ok: false, error: "not_settable", tag: el.tagName.toLowerCase() };
  }
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
  return { ok: true, ref, name: accName(el), selector: selectorFor(el), value: el.tagName === "SELECT" ? el.options[el.selectedIndex]?.text.trim() : el.value };
}

// The URL behind a ref: link target, image/video source, or background image.
function doSourceOf(ref) {
  const el = resolve(ref) || null;
  if (!el) return { ok: false, error: "stale_ref", ref };
  const img = el.tagName === "IMG" ? el : el.querySelector?.("img");
  const media = el.tagName === "VIDEO" || el.tagName === "AUDIO" || el.tagName === "SOURCE" ? el : null;
  const bg = getComputedStyle(el).backgroundImage.match(/url\(["']?(.*?)["']?\)/)?.[1];
  const url = img?.currentSrc || img?.src || media?.currentSrc || media?.src || el.href || bg || null;
  if (!url) return { ok: false, error: "no_source", ref };
  return { ok: true, ref, url: new URL(url, location.href).href, kind: img ? "image" : media ? "media" : el.href ? "link" : "background" };
}

// Whether a field holds something, without revealing it (password fields
// filled by Chrome's autofill).
function doFilled(ref) {
  const el = resolve(ref);
  if (!el) return { ok: false, error: "stale_ref", ref };
  return { ok: true, ref, filled: String(el.value ?? "").length > 0 };
}

// Select an element's text so a following copy/cut takes it.
function doSelectText(ref) {
  const el = resolve(ref);
  if (!el) return { ok: false, error: "stale_ref", ref };
  el.focus?.();
  if (typeof el.select === "function") {
    el.select();
  } else {
    const range = document.createRange();
    range.selectNodeContents(el);
    const sel = getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  }
  return { ok: true, ref, chars: String(getSelection().toString() || el.value || "").length };
}

// ---- "Watch me": record what the HUMAN does -----------------------------------
// While watching, real (isTrusted) user clicks, typed text, select/checkbox
// changes and Enter/Tab/Escape become skill steps in the same v2 format replay
// uses. Typed text is captured once per field when it's committed (change,
// Enter, blur) - not per keystroke. Password fields are NEVER captured: the
// step types {{password}} instead, filled in at replay time.

// Rows/list items in apps like Messenger, Gmail and Slack are clickable but not
// buttons or links.
const WATCH_EXTRA = "[role=row],[role=listitem],[role=gridcell],[role=treeitem],[role=article],[tabindex]:not([tabindex='-1'])";

// A name for what the human clicked: the control's own name if it is short,
// else the nearest aria-label above the click, else the clicked text itself.
function clickName(el, target) {
  const own = accName(el);
  if (own && own.length <= 80 && own.split("\n").length <= 2) return own.split("\n")[0].trim();
  for (let n = target, i = 0; n && n !== document.body && i < 6; n = n.parentElement, i++) {
    const label = n.getAttribute?.("aria-label");
    if (label && label.length <= 80) return label;
  }
  return shortText(target) || shortText(el) || target.getAttribute?.("alt") || target.getAttribute?.("title") || "";
}

// A selector built only from positions (no id / data-testid / name / label).
const isWeakSelector = (sel) => !/[#\[]/.test(sel || "");

let watching = false;
const pendingText = new Map();   // field -> value typed since the last flush
let lastEnterAt = 0;             // Enter in a form also "clicks" its submit button

function emit(step, point) {
  try { chrome.runtime.sendMessage({ type: "watch_event", step, url: location.href, point, title: document.title }); } catch {}
}
function locatorOf(el) {
  return { selector: selectorFor(el), name: accName(el) };
}
const isTextField = (el) => el && (el.tagName === "TEXTAREA" ||
  el.tagName === "INPUT" && !["checkbox", "radio", "file", "submit", "button", "reset", "image", "range", "color", "date", "time", "datetime-local", "month", "week"].includes(el.type));
const isSecret = (el) => el?.tagName === "INPUT" && el.type === "password";

function flushText(el) {
  if (!pendingText.has(el)) return;
  pendingText.delete(el);
  const loc = locatorOf(el);
  emit({ v: 2, type: "mouse_click", locator: loc, args: {} });
  emit({ v: 2, type: "key", locator: null, args: { keys: ["cmd+a", "Backspace"] } });
  emit({ v: 2, type: "insert_text", locator: null, args: { text: isSecret(el) ? "{{password}}" : el.value }, ...(isSecret(el) ? { secret: true } : {}) });
}

function onWatchClick(e) {
  if (!watching || !e.isTrusted) return;
  const el = e.target.closest?.(INTERACTIVE + "," + WATCH_EXTRA) || e.target;
  if (el.id === "__ba_labels" || el.closest?.("#__ba_labels")) return;
  if (isTextField(el)) return;                       // the field's text is recorded on commit
  // detail 0 = not a mouse click: the browser clicking the submit button for
  // an Enter we already recorded. Replaying both would submit twice.
  if (e.detail === 0 && Date.now() - lastEnterAt < 500) return;
  if (el.tagName === "SELECT" || el.tagName === "OPTION") return;   // recorded as a value on change
  const selector = selectorFor(el);
  const locator = { selector, name: clickName(el, e.target), text: shortText(e.target) || shortText(el), role: el.getAttribute("role") || el.tagName.toLowerCase() };
  if (isWeakSelector(selector)) locator.weak = true;
  // the point (viewport px) is only for the picture of the click, not replay
  emit({ v: 2, type: "mouse_click", locator, args: e.detail === 2 ? { clickCount: 2 } : {} },
    { x: e.clientX, y: e.clientY, dpr: devicePixelRatio, vw: innerWidth, vh: innerHeight });
}
function onWatchInput(e) {
  if (!watching || !e.isTrusted) return;
  if (isTextField(e.target)) pendingText.set(e.target, true);
}
function onWatchChange(e) {
  if (!watching || !e.isTrusted) return;
  const el = e.target;
  if (isTextField(el)) { flushText(el); return; }
  if (el.tagName === "SELECT") {
    emit({ v: 2, type: "set_value", locator: locatorOf(el), args: { value: el.options[el.selectedIndex]?.text.trim() } });
  } else if (el.tagName === "INPUT" && ["date", "time", "datetime-local", "month", "week", "range", "color"].includes(el.type)) {
    emit({ v: 2, type: "set_value", locator: locatorOf(el), args: { value: el.value } });
  }
}
function onWatchKey(e) {
  if (!watching || !e.isTrusted) return;
  if (!["Enter", "Tab", "Escape"].includes(e.key)) return;
  if (isTextField(e.target)) flushText(e.target);    // commit the text before the key that submits it
  if (e.key === "Enter") lastEnterAt = Date.now();
  const mods = [e.metaKey && "cmd", e.ctrlKey && "ctrl", e.altKey && "alt", e.shiftKey && "shift"].filter(Boolean);
  emit({ v: 2, type: "key", locator: null, args: { keys: [[...mods, e.key].join("+")] } });
}
function onWatchBlur(e) {
  if (watching && isTextField(e.target)) flushText(e.target);
}

function setWatching(on) {
  if (on === watching) return;
  watching = on;
  const add = on ? addEventListener : removeEventListener;
  add("click", onWatchClick, true);
  add("input", onWatchInput, true);
  add("change", onWatchChange, true);
  add("keydown", onWatchKey, true);
  add("blur", onWatchBlur, true);
  if (!on) pendingText.clear();
}

// A page that loads while a watch is running joins it.
try {
  chrome.runtime.sendMessage({ type: "watch_status" }, (r) => { if (r?.watching) setWatching(true); void chrome.runtime.lastError; });
} catch {}

chrome.runtime.onMessage.addListener((cmd, _sender, reply) => {
  switch (cmd.type) {
    case "snapshot":  reply(buildIndex()); break;
    case "click":     reply(doClick(cmd.ref)); break;
    case "type":      reply(doType(cmd.ref, cmd.text, cmd.submit)); break;
    case "read":      reply(doRead(cmd.ref)); break;
    case "paste":     reply(doPaste(cmd.text)); break;
    case "rect":      reply(doRect(cmd.ref, cmd.scroll !== false)); break;
    case "describe":  reply(doRect(cmd.ref, false)); break;
    case "rect_sel":  reply(doRectSel(cmd.selector, cmd.scroll !== false)); break;
    case "durable_ref": reply(doDurableRef(cmd.selector, cmd.name, cmd.text, cmd.weak)); break;
    case "mark":      reply(doMark(cmd.ref)); break;
    case "unmark":    reply(doUnmark()); break;
    case "labels":    reply(doLabels(cmd.on)); break;
    case "read_page": reply(doReadPage(cmd.offset, cmd.limit)); break;
    case "tables":    reply(doTables(cmd.index)); break;
    case "assert":    reply(doAssert(cmd)); break;
    case "frames":    reply(doFrames()); break;
    case "select_text": reply(doSelectText(cmd.ref)); break;
    case "filled":    reply(doFilled(cmd.ref)); break;
    case "set_value": reply(doSetValue(cmd.ref, cmd.value)); break;
    case "source_of": reply(doSourceOf(cmd.ref)); break;
    case "wait_for":  doWaitFor(cmd).then(reply); break;
    case "click_sel": reply(doClickSel(cmd.selector, cmd.name)); break;
    case "type_sel":  reply(doTypeSel(cmd.selector, cmd.name, cmd.text, cmd.submit)); break;
    case "watch":     setWatching(!!cmd.on); reply({ ok: true, watching }); break;
    default:          reply({ ok: false, error: "unknown_page_command", type: cmd.type });
  }
  return true; // async reply
});
