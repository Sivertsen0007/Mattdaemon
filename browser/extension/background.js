// Mattdaemon Browser Agent - service worker.
//
// Connects to the local bridge daemon over a WebSocket (localhost only).
// The bridge relays commands from the terminal CLI (local mode) and, later,
// from the VPS over an outbound tunnel (M4). This worker turns each command
// into a Chrome action: navigate tabs itself, drive trusted input through
// CDP (cdp.js), or forward page-level work (snapshot / click / type / read)
// to the content script in the target tab.
//
// MV3 service workers sleep after ~30s idle; a chrome.alarms heartbeat keeps
// the socket warm and reconnects if it dropped.

importScripts("cdp.js", "find.js");

const VERSION = chrome.runtime.getManifest().version;
const DEFAULT_BRIDGE = "ws://127.0.0.1:8777";
const RECONNECT_MS = 2000;

let socket = null;
let targetTabId = null; // the tab the agent is currently operating on

// ---- identity + dedicated window -------------------------------------------
// Each browser/profile gets a stable instanceId so the bridge can tell several
// connected browsers apart. Clicking the toolbar icon dedicates the current
// window: the agent then only works in that window, and keeps its tabs in a
// green "Mattdaemon" tab group.

let dedicatedWindowId = null;
let groupId = null;
const agentTabs = new Set();   // tabs the agent opened itself (safe to close)

async function identity() {
  let { instanceId, label } = await chrome.storage.local.get(["instanceId", "label"]);
  if (!instanceId) {
    instanceId = crypto.randomUUID();
    await chrome.storage.local.set({ instanceId });
  }
  const brands = (navigator.userAgentData?.brands || []).map(b => b.brand)
    .filter(b => !/not.?a.?brand|chromium/i.test(b));
  return { instanceId, label: label || "", brand: brands[0] || "Chromium" };
}

async function restoreDedication() {
  const { watch: w0 } = await chrome.storage.session.get("watch");
  if (w0?.on) { watch = w0; await paintBadge(); }
  const { dedicatedWindowId: w } = await chrome.storage.session.get("dedicatedWindowId");
  if (w == null) return;
  try { await chrome.windows.get(w); dedicatedWindowId = w; } catch { await chrome.storage.session.remove("dedicatedWindowId"); }
  await paintBadge();
}

async function paintBadge() {
  const rec = typeof watch !== "undefined" && watch.on;
  await chrome.action.setBadgeBackgroundColor({ color: humanPaused ? "#e8a33d" : rec ? "#e5484d" : "#3fca7a" });
  await chrome.action.setBadgeText({ text: humanPaused ? "YOU" : rec ? "REC" : dedicatedWindowId != null ? "ON" : "" });
  await chrome.action.setTitle({
    title: dedicatedWindowId != null
      ? `Mattdaemon Browser Agent - dedicated to window ${dedicatedWindowId} (click to release)`
      : "Mattdaemon Browser Agent - click to dedicate this window"
  });
}

async function setDedicated(windowId) {
  dedicatedWindowId = windowId;
  groupId = null;
  if (windowId == null) await chrome.storage.session.remove("dedicatedWindowId");
  else await chrome.storage.session.set({ dedicatedWindowId: windowId });
  if (targetTabId !== null) {
    try { const t = await chrome.tabs.get(targetTabId); if (windowId != null && t.windowId !== windowId) targetTabId = null; } catch { targetTabId = null; }
  }
  await paintBadge();
  const { label } = await identity();
  send({ type: "dedicated", on: windowId != null, windowId, label });
}

chrome.action.onClicked.addListener(async (tab) => {
  await setDedicated(dedicatedWindowId === tab.windowId ? null : tab.windowId);
});
chrome.windows.onRemoved.addListener((windowId) => {
  if (windowId === dedicatedWindowId) setDedicated(null);
});

// ---- system clipboard (via the offscreen document) ---------------------------

async function ensureOffscreen() {
  const existing = await chrome.runtime.getContexts?.({ contextTypes: ["OFFSCREEN_DOCUMENT"] });
  if (existing?.length) return;
  try {
    await chrome.offscreen.createDocument({
      url: "offscreen.html",
      reasons: ["CLIPBOARD"],
      justification: "Read and write the system clipboard for copy/paste tasks"
    });
  } catch (e) {
    if (!/single offscreen/i.test(String(e))) throw e;
  }
}

async function clipboard(op, data = {}) {
  await ensureOffscreen();
  return await chrome.runtime.sendMessage({ target: "offscreen", op, ...data });
}

// Copy/cut what is selected in the page (optionally select a ref first),
// using the real Cmd+C / Cmd+X so the page's own copy handlers run (Sheets
// puts TSV + HTML on the clipboard), then read back what landed there.
async function copyFromPage(ref, combo) {
  const tabId = await ensureTab();
  if (ref) {
    const { frameId, ref: local } = parseRef(ref);
    const sel = await pageCall(tabId, { type: "select_text", ref: local }, frameId);
    if (!sel.ok) return sel;
  }
  const marker = `__mattdaemon_${Date.now()}__`;
  await clipboard("write", { text: marker });
  await CDP.key(tabId, [combo]);
  for (let i = 0; i < 20; i++) {
    const r = await clipboard("read");
    if (r.text !== marker) return { ok: true, text: r.text, html: r.html };
    await new Promise(res => setTimeout(res, 100));
  }
  return { ok: false, error: "nothing_copied" };
}

// ---- human take-over -----------------------------------------------------------
// Right-click the toolbar icon: "Take over" pauses the agent (the bridge's kill
// switch) so the human can work; "Give back" resumes it.
let humanPaused = false;

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: "ba-takeover", title: "Take over (pause the agent)", contexts: ["action"] });
    chrome.contextMenus.create({ id: "ba-giveback", title: "Give back (resume the agent)", contexts: ["action"] });
    chrome.contextMenus.create({ id: "ba-watch", title: "Watch me (record what I do)", contexts: ["action"] });
    chrome.contextMenus.create({ id: "ba-watch-stop", title: "Stop watching", contexts: ["action"] });
  });
});
chrome.contextMenus.onClicked.addListener(async (info) => {
  if (info.menuItemId === "ba-watch") { await setWatch(true); return; }
  if (info.menuItemId === "ba-watch-stop") { await setWatch(false); return; }
  if (info.menuItemId !== "ba-takeover" && info.menuItemId !== "ba-giveback") return;
  humanPaused = info.menuItemId === "ba-takeover";
  send({ type: "human", action: humanPaused ? "pause" : "resume" });
  await paintBadge();
});

// ---- "Watch me": record what the human does -----------------------------------
// The content scripts capture the user's own clicks/typing; this worker scopes
// them (the dedicated window, if any), adds typed-URL navigations, and streams
// them to the bridge, which appends them to a skill.
let watch = { on: false, name: null };

const inScope = (tab) => !!tab && (dedicatedWindowId == null || tab.windowId === dedicatedWindowId);

async function setWatch(on, name) {
  watch = { on, name: on ? (name || `watched-${new Date().toISOString().slice(0, 16).replace(/[:T]/g, "-")}`) : watch.name };
  await chrome.storage.session.set({ watch });
  const tabs = await chrome.tabs.query(dedicatedWindowId != null ? { windowId: dedicatedWindowId } : {});
  for (const t of tabs) {
    if (!/^https?:|^file:/.test(t.url || "")) continue;
    try { await chrome.tabs.sendMessage(t.id, { type: "watch", on }); }
    catch {
      // no content script yet (tab opened before a reload): inject; it joins the watch itself
      if (on) await chrome.scripting.executeScript({ target: { tabId: t.id, allFrames: true }, files: ["content.js"] }).catch(() => {});
    }
  }
  send({ type: on ? "watch_started" : "watch_stopped", name: watch.name });
  await paintBadge();
  return { ok: true, watching: on, name: watch.name };
}

// A small picture of where the human clicked: the visible tab, cropped around
// the click, with a green ring on the spot. Taken right after the click.
async function clickPicture(tab, point) {
  try {
    const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, { format: "png" });
    const bmp = await createImageBitmap(await (await fetch(dataUrl)).blob());
    const s = bmp.width / (point.vw || bmp.width);           // CSS px -> image px
    const W = Math.round(480 * s), H = Math.round(300 * s);
    const cx = point.x * s, cy = point.y * s;
    const sx = Math.max(0, Math.min(bmp.width - W, cx - W / 2)), sy = Math.max(0, Math.min(bmp.height - H, cy - H / 2));
    const canvas = new OffscreenCanvas(W, H);
    const g = canvas.getContext("2d");
    g.drawImage(bmp, sx, sy, W, H, 0, 0, W, H);
    g.lineWidth = 4 * s; g.strokeStyle = "#3fca7a";
    g.beginPath(); g.arc(cx - sx, cy - sy, 18 * s, 0, Math.PI * 2); g.stroke();
    const blob = await canvas.convertToBlob({ type: "image/png" });
    const bytes = new Uint8Array(await blob.arrayBuffer());
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    return "data:image/png;base64," + btoa(bin);
  } catch {
    return null;   // capture is rate-limited / not allowed on some pages: the step still counts
  }
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  if (msg?.type === "watch_status") { reply({ watching: watch.on && inScope(sender.tab) }); return; }
  if (msg?.type === "watch_event") {
    if (!watch.on || !inScope(sender.tab)) return;
    const page = { url: msg.url, title: msg.title };
    if (msg.point && sender.frameId === 0) {
      clickPicture(sender.tab, msg.point).then(picture => send({ type: "watched_step", name: watch.name, step: msg.step, page, picture }));
    } else {
      send({ type: "watched_step", name: watch.name, step: msg.step, page });
    }
  }
});

// URLs the human types (or picks from bookmarks) are steps too; link clicks are
// not - replaying the click navigates by itself.
chrome.webNavigation.onCommitted.addListener(async (d) => {
  if (!watch.on || d.frameId !== 0 || !["typed", "auto_bookmark", "generated"].includes(d.transitionType)) return;
  const tab = await chrome.tabs.get(d.tabId).catch(() => null);
  if (inScope(tab)) send({ type: "watched_step", name: watch.name, step: { type: "navigate", url: d.url } });
});

// ---- popups (OAuth / SSO / "Sign in with Google") ---------------------------
// When the page the agent drives opens a popup, the agent follows it; when the
// popup closes it returns to the page that opened it. Popups are allowed even
// outside a dedicated window, since the site chose where they open.
const popupOpener = new Map();   // popup tabId -> opener tabId

chrome.tabs.onCreated.addListener((tab) => {
  if (tab.openerTabId == null || tab.openerTabId !== targetTabId) return;
  chrome.windows.get(tab.windowId).then((win) => {
    if (win.type !== "popup") return;
    popupOpener.set(tab.id, tab.openerTabId);
    targetTabId = tab.id;
  }).catch(() => {});
});
chrome.tabs.onRemoved.addListener((tabId) => {
  if (!popupOpener.has(tabId)) return;
  if (targetTabId === tabId) targetTabId = popupOpener.get(tabId);
  popupOpener.delete(tabId);
});

// ---- downloads -------------------------------------------------------------------
// Files land in ~/Downloads/Mattdaemon/ so they are easy to find and re-upload.

function waitForDownload(id, timeoutMs = 120000) {
  return new Promise((resolve) => {
    const finish = async (ok, error) => {
      clearTimeout(t);
      chrome.downloads.onChanged.removeListener(onChange);
      const [item] = await chrome.downloads.search({ id });
      resolve({ ok, downloadId: id, path: item?.filename, bytes: item?.fileSize, mime: item?.mime, url: item?.finalUrl || item?.url, ...(error ? { error } : {}) });
    };
    const onChange = (d) => {
      if (d.id !== id) return;
      if (d.state?.current === "complete") finish(true);
      else if (d.state?.current === "interrupted") finish(false, d.error?.current || "interrupted");
    };
    const t = setTimeout(() => finish(false, "timeout"), timeoutMs);
    chrome.downloads.onChanged.addListener(onChange);
    chrome.downloads.search({ id }).then(([item]) => { if (item?.state === "complete") finish(true); });
  });
}

function downloadName(url, name) {
  if (name) return `Mattdaemon/${name.replace(/[\/:*?"<>|]/g, "_")}`;
  try {
    const base = decodeURIComponent(new URL(url).pathname.split("/").pop() || "");
    if (base && base.includes(".")) return `Mattdaemon/${base.replace(/[\/:*?"<>|]/g, "_")}`;
  } catch {}
  return undefined;   // let Chrome name it (Content-Disposition)
}

// The next download the page itself starts (after clicking an Export button).
function nextDownload(timeoutMs) {
  return new Promise((resolve) => {
    const t = setTimeout(() => { chrome.downloads.onCreated.removeListener(on); resolve(null); }, timeoutMs);
    const on = (item) => { clearTimeout(t); chrome.downloads.onCreated.removeListener(on); resolve(item); };
    chrome.downloads.onCreated.addListener(on);
  });
}

// Agent-opened tabs in the dedicated window live in one green group.
async function adoptTab(tabId) {
  if (dedicatedWindowId == null || !chrome.tabGroups) return;
  try {
    if (groupId !== null) {
      try { await chrome.tabGroups.get(groupId); } catch { groupId = null; }
    }
    groupId = await chrome.tabs.group({ tabIds: [tabId], ...(groupId !== null ? { groupId } : { createProperties: { windowId: dedicatedWindowId } }) });
    await chrome.tabGroups.update(groupId, { title: "Mattdaemon", color: "green" });
  } catch {}
}

async function bridgeUrl() {
  const { bridgeUrl } = await chrome.storage.sync.get("bridgeUrl");
  return bridgeUrl || DEFAULT_BRIDGE;
}

// Which folder Chrome loaded us from. Mattdaemon writes mattdaemon-install.json
// into the copy it manages, so it can tell that copy (which it updates and
// reloads by itself) from an old one loaded from somewhere else.
async function installInfo() {
  try {
    const r = await fetch(chrome.runtime.getURL("mattdaemon-install.json"));
    return r.ok ? await r.json() : {};
  } catch { return {}; }
}

async function connect() {
  const url = await bridgeUrl();
  try {
    socket = new WebSocket(url);
  } catch (e) {
    scheduleReconnect();
    return;
  }
  socket.onopen = async () => {
    const id = await identity();
    const install = await installInfo();
    send({ type: "hello", role: "extension", version: VERSION, install: install.dir || "", ...id, dedicated: dedicatedWindowId != null, windowId: dedicatedWindowId });
  };
  socket.onmessage = async (ev) => {
    let cmd;
    try { cmd = JSON.parse(ev.data); } catch { return; }
    if (cmd.type === "ping") { send({ type: "pong", id: cmd.id }); return; }
    const result = await handleCommand(cmd);
    // Envelope fields last, so a result can never overwrite the message id.
    send({ ...result, type: "result", id: cmd.id });
  };
  socket.onclose = () => { socket = null; scheduleReconnect(); };
  socket.onerror = () => { try { socket.close(); } catch {} };
}

function scheduleReconnect() {
  setTimeout(connect, RECONNECT_MS);
}

function send(obj) {
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify(obj));
  }
}

// Ensure we have a tab to drive; create one if needed.
// The tab the agent works in. SAFETY: it is only ever a tab the agent opened
// or was told to use (newtab / use / window new), or the active tab of a window
// the human dedicated. It never silently falls back to whatever tab the human
// has in front - after an extension reload that once meant typing into the
// user's Facebook tab (2026-10-20).
async function ensureTab() {
  if (targetTabId !== null) {
    try {
      const t = await chrome.tabs.get(targetTabId);
      if (dedicatedWindowId == null || t.windowId === dedicatedWindowId || popupOpener.has(t.id)) return targetTabId;
    } catch {}
    targetTabId = null;
  }
  if (dedicatedWindowId == null) throw new Error("no_target_tab");
  const where = { windowId: dedicatedWindowId };
  const [active] = await chrome.tabs.query({ active: true, ...where });
  if (active) { targetTabId = active.id; return targetTabId; }
  const tab = await chrome.tabs.create({ url: "about:blank", ...(dedicatedWindowId != null ? { windowId: dedicatedWindowId } : {}) });
  targetTabId = tab.id;
  await adoptTab(tab.id);
  return targetTabId;
}

function inDedicatedWindow(tab) {
  return dedicatedWindowId == null || tab.windowId === dedicatedWindowId;
}

function waitForLoad(tabId, timeoutMs = 20000) {
  return new Promise((resolve) => {
    const t = setTimeout(() => { cleanup(); resolve(false); }, timeoutMs);
    function listener(id, info) {
      if (id === tabId && info.status === "complete") { cleanup(); resolve(true); }
    }
    function cleanup() { clearTimeout(t); chrome.tabs.onUpdated.removeListener(listener); }
    chrome.tabs.onUpdated.addListener(listener);
  });
}

// Refs from the top frame look like "e12"; refs inside an iframe carry the
// frame: "f3e12". The content script in each frame only knows its own "eN".
function parseRef(ref) {
  const m = /^f(\d+)(e\d+)$/.exec(String(ref ?? ""));
  return m ? { frameId: Number(m[1]), ref: m[2] } : { frameId: 0, ref };
}

// Tabs that were open before the extension (re)loaded have no content script.
// Inject it on demand instead of making anyone reload the page.
async function sendToFrame(tabId, msg, frameId) {
  try {
    return await chrome.tabs.sendMessage(tabId, msg, { frameId });
  } catch (e) {
    if (!/Receiving end does not exist/i.test(String(e))) throw e;
    await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, files: ["content.js"] }).catch(() => {});
    return await chrome.tabs.sendMessage(tabId, msg, { frameId });
  }
}

async function forwardToPage(cmd) {
  const tabId = await ensureTab();
  const { frameId, ref } = parseRef(cmd.ref);
  try {
    const reply = sendToFrame(tabId, { ...cmd, ref }, frameId);
    // A click that opens alert/confirm blocks the page, so the content script
    // can't answer until the dialog is handled. Report the dialog instead.
    if (!CDP.isAttached(tabId)) return await reply;
    const opened = CDP.nextDialog(tabId);
    try {
      return await Promise.race([reply, opened.then(dialog => ({ ok: true, dialog }))]);
    } finally {
      opened.cancel();
    }
  } catch (e) {
    // Content script not present (e.g. chrome:// page or not yet injected).
    return { ok: false, error: "no_content_script", detail: String(e) };
  }
}

// Direct content-script call on a known tab (helpers that never block).
async function pageCall(tabId, msg, frameId = 0) {
  try { return await sendToFrame(tabId, msg, frameId); }
  catch (e) { return { ok: false, error: "no_content_script", detail: String(e) }; }
}

// Top-left of each frame in top-level viewport coordinates. Children are
// matched to their <iframe> element in the parent by URL (cross-origin
// frames can't tell us where they are themselves).
async function frameOffsets(tabId) {
  const frames = (await chrome.webNavigation.getAllFrames({ tabId })) || [];
  const offsets = new Map([[0, { x: 0, y: 0 }]]);
  const byParent = new Map();
  for (const f of frames) {
    if (f.frameId === 0) continue;
    if (!byParent.has(f.parentFrameId)) byParent.set(f.parentFrameId, []);
    byParent.get(f.parentFrameId).push(f);
  }
  const queue = [0];
  while (queue.length) {
    const parentId = queue.shift();
    const children = byParent.get(parentId) || [];
    if (!children.length) continue;
    const info = await pageCall(tabId, { type: "frames" }, parentId);
    const slots = info.ok ? [...info.frames] : [];
    const base = offsets.get(parentId);
    for (const child of children) {
      let i = slots.findIndex(s => s.src === child.url);
      if (i < 0) i = slots.findIndex(s => s.src && child.url.startsWith(s.src.split("#")[0]));
      if (i < 0) i = slots.findIndex(s => !s.src || s.src === "about:blank");
      const slot = i >= 0 ? slots.splice(i, 1)[0] : { x: 0, y: 0 };
      offsets.set(child.frameId, { x: base.x + slot.x, y: base.y + slot.y });
      queue.push(child.frameId);
    }
  }
  return { frames, offsets };
}

// A target is either a ref ("e12" / "f3e12") or viewport coordinates ("120,340").
async function pointOf(tabId, target, scroll = true) {
  const m = /^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$/.exec(String(target ?? ""));
  if (m) return { ok: true, x: Number(m[1]), y: Number(m[2]) };
  if (!target) return { ok: false, error: "no_target" };
  if (String(target).startsWith("css:")) return await pageCall(tabId, { type: "rect_sel", selector: String(target).slice(4), scroll }, 0);
  const { frameId, ref } = parseRef(target);
  const r = await pageCall(tabId, { type: "rect", ref, scroll }, frameId);
  if (!r.ok || frameId === 0) return r;
  const off = (await frameOffsets(tabId)).offsets.get(frameId) || { x: 0, y: 0 };
  return { ...r, x: r.x + off.x, y: r.y + off.y };
}

// Snapshot of the top frame plus every iframe that has our content script.
async function snapshotAll(tabId) {
  const top = await pageCall(tabId, { type: "snapshot" }, 0);
  if (!top.ok) return top;
  let frames = [];
  try { frames = await chrome.webNavigation.getAllFrames({ tabId }) || []; } catch {}
  const subframes = [];
  for (const f of frames) {
    if (f.frameId === 0) continue;
    const snap = await pageCall(tabId, { type: "snapshot" }, f.frameId);
    if (!snap.ok || !snap.count) continue;
    subframes.push({ frameId: f.frameId, url: f.url, count: snap.count });
    for (const el of snap.elements) top.elements.push({ ...el, ref: `f${f.frameId}${el.ref}`, frame: f.frameId });
  }
  top.count = top.elements.length;
  if (subframes.length) top.frames = subframes;
  return top;
}

async function handleCommand(cmd) {
  try {
    switch (cmd.type) {
      case "navigate": {
        const tabId = await ensureTab();
        await chrome.tabs.update(tabId, { url: cmd.url });
        const loaded = await waitForLoad(tabId);
        return { ok: loaded, url: cmd.url };
      }
      case "new_tab": {
        const tab = await chrome.tabs.create({ url: cmd.url || "about:blank", active: true, ...(dedicatedWindowId != null ? { windowId: dedicatedWindowId } : {}) });
        targetTabId = tab.id;
        agentTabs.add(tab.id);
        await adoptTab(tab.id);
        const loaded = cmd.url ? await waitForLoad(tab.id) : true;
        return { ok: loaded, tabId: tab.id, url: cmd.url };
      }
      case "screenshot": {
        const tabId = await ensureTab();
        let clip = null;
        if (cmd.labels) await pageCall(tabId, { type: "labels", on: true });
        try {
          if (cmd.ref) {
            const r = await pageCall(tabId, { type: "rect", ref: cmd.ref });
            if (!r.ok) return r;
            clip = r.rect;
          }
          return await CDP.screenshot(tabId, { full: !!cmd.full, clip });
        } finally {
          if (cmd.labels) await pageCall(tabId, { type: "labels", on: false });
        }
      }
      // ---- trusted input (CDP) ----
      case "key":
        return await CDP.key(await ensureTab(), cmd.keys || []);
      case "insert_text":
        return await CDP.insertText(await ensureTab(), cmd.text);
      case "mouse_click": {
        const tabId = await ensureTab();
        const p = await pointOf(tabId, cmd.target);
        if (!p.ok) return p;
        const r = await CDP.click(tabId, p.x, p.y, { button: cmd.button || "left", clickCount: cmd.clickCount || 1 });
        return { ...r, name: p.name, selector: p.selector, ref: p.ref };
      }
      case "hover": {
        const tabId = await ensureTab();
        const p = await pointOf(tabId, cmd.target);
        if (!p.ok) return p;
        return { ...(await CDP.hover(tabId, p.x, p.y)), name: p.name, selector: p.selector };
      }
      case "drag": {
        const tabId = await ensureTab();
        const from = await pointOf(tabId, cmd.from);
        if (!from.ok) return from;
        const to = await pointOf(tabId, cmd.to);
        if (!to.ok) return to;
        return await CDP.drag(tabId, { x: from.x, y: from.y }, { x: to.x, y: to.y });
      }
      case "scroll": {
        const tabId = await ensureTab();
        let p = { x: 400, y: 300 };
        if (cmd.target) { p = await pointOf(tabId, cmd.target, false); if (!p.ok) return p; }
        return await CDP.scroll(tabId, p.x, p.y, cmd.dx || 0, cmd.dy || 0);
      }
      case "scroll_to":
        return await forwardToPage({ type: "rect", ref: cmd.ref });
      case "dialog": {
        const tabId = await ensureTab();
        if (cmd.action === "status") return { ok: true, dialog: CDP.openDialog(tabId) };
        return await CDP.handleDialog(tabId, cmd.action === "accept", cmd.text);
      }
      case "upload": {
        const tabId = await ensureTab();
        const m = await pageCall(tabId, { type: "mark", ref: cmd.ref });
        if (!m.ok) return m;
        try {
          return { ...(await CDP.setFiles(tabId, m.selector, cmd.files || [])), name: m.name };
        } finally {
          await pageCall(tabId, { type: "unmark" });
        }
      }
      case "detach":
        await CDP.detach(await ensureTab());
        return { ok: true, detached: true };
      case "tabs": {
        const tabs = await chrome.tabs.query(dedicatedWindowId != null ? { windowId: dedicatedWindowId } : {});
        return { ok: true, dedicatedWindowId, tabs: tabs.map(t => ({ id: t.id, url: t.url, title: t.title, active: t.active, windowId: t.windowId })) };
      }
      case "reload_extension": {
        // Picks up edited extension files without a trip to chrome://extensions.
        setTimeout(() => chrome.runtime.reload(), 100);
        return { ok: true, reloading: true };
      }
      case "reload_tab": {
        const tabId = await ensureTab();
        await chrome.tabs.reload(tabId);
        const loaded = await waitForLoad(tabId);
        return { ok: loaded, tabId };
      }
      case "use_tab": {
        const t = await chrome.tabs.get(cmd.tabId);
        if (!inDedicatedWindow(t)) return { ok: false, error: "outside_dedicated_window", dedicatedWindowId };
        targetTabId = cmd.tabId;
        return { ok: true, targetTabId };
      }
      // ---- clipboard ----
      case "clip_read":
        return await clipboard("read");
      case "clip_write":
        return await clipboard("write", { text: cmd.text, html: cmd.html });
      case "copy":
        return await copyFromPage(cmd.ref, "cmd+c");
      case "cut":
        return await copyFromPage(cmd.ref, "cmd+x");
      case "paste_clip": {
        // Real Cmd+V of the system clipboard; write it first when text is given.
        if (cmd.text !== undefined) await clipboard("write", { text: cmd.text, html: cmd.html });
        return await CDP.key(await ensureTab(), ["cmd+v"]);
      }
      // ---- files ----
      case "download": {
        let url = cmd.url;
        if (!url && cmd.ref) {
          const src = await forwardToPage({ type: "source_of", ref: cmd.ref });
          if (!src.ok) return src;
          url = src.url;
        }
        if (!url) return { ok: false, error: "no_url" };
        const filename = downloadName(url, cmd.name);
        const id = await chrome.downloads.download({ url, ...(filename ? { filename } : {}), conflictAction: "uniquify" });
        return await waitForDownload(id);
      }
      case "await_download": {
        // Arm first, then the caller clicks; resolves with the finished file.
        const item = await nextDownload(Math.min(cmd.timeoutMs || 30000, 55000));
        if (!item) return { ok: false, error: "no_download_started" };
        return await waitForDownload(item.id);
      }
      case "drop_files": {
        const tabId = await ensureTab();
        const p = await pointOf(tabId, cmd.target);
        if (!p.ok) return p;
        return await CDP.dropFiles(tabId, p.x, p.y, cmd.files || []);
      }
      case "pdf":
        return await CDP.printPdf(await ensureTab(), { landscape: !!cmd.landscape });
      case "source_of":
        return await forwardToPage({ type: "source_of", ref: cmd.ref });
      case "durable_ref":
        return await pageCall(await ensureTab(), { type: "durable_ref", selector: cmd.selector, name: cmd.name, text: cmd.text, weak: cmd.weak }, 0);
      // ---- tabs / windows ----
      case "back":
      case "forward": {
        const tabId = await ensureTab();
        await (cmd.type === "back" ? chrome.tabs.goBack(tabId) : chrome.tabs.goForward(tabId)).catch(() => {});
        return { ok: await waitForLoad(tabId, 15000) };
      }
      case "stop":
        await CDP.attach(await ensureTab()).then(() => chrome.debugger.sendCommand({ tabId: targetTabId }, "Page.stopLoading"));
        return { ok: true };
      case "close_tab": {
        // Only tabs the agent opened, unless forced (force is gated by the rules).
        const tabId = cmd.tabId ?? await ensureTab();
        if (!agentTabs.has(tabId) && !cmd.force) return { ok: false, error: "not_an_agent_tab", tabId };
        await chrome.tabs.remove(tabId);
        agentTabs.delete(tabId);
        if (targetTabId === tabId) targetTabId = null;
        return { ok: true, closed: tabId };
      }
      case "window": {
        if (cmd.op === "new") {
          const win = await chrome.windows.create({ url: cmd.url || "about:blank", focused: !!cmd.focus, width: cmd.width, height: cmd.height });
          targetTabId = win.tabs?.[0]?.id ?? null;
          if (targetTabId != null) agentTabs.add(targetTabId);
          if (cmd.dedicate) await setDedicated(win.id);
          return { ok: true, windowId: win.id, tabId: targetTabId };
        }
        const tab = await chrome.tabs.get(await ensureTab());
        await chrome.windows.update(tab.windowId, { ...(cmd.width ? { width: cmd.width } : {}), ...(cmd.height ? { height: cmd.height } : {}), ...(cmd.state ? { state: cmd.state } : {}) });
        return { ok: true, windowId: tab.windowId };
      }
      case "describe_css":
        return await pageCall(await ensureTab(), { type: "rect_sel", selector: cmd.selector, scroll: false }, 0);
      case "where": {
        const tab = await chrome.tabs.get(await ensureTab());
        return { ok: true, tabId: tab.id, url: tab.url, title: tab.title, windowId: tab.windowId };
      }
      case "select_text":
        return await forwardToPage({ type: "select_text", ref: cmd.ref });
      case "filled":
        return await forwardToPage({ type: "filled", ref: cmd.ref });
      case "set_value":
        return await forwardToPage({ type: "set_value", ref: cmd.ref, value: cmd.value });
      case "watch_control":
        return await setWatch(!!cmd.on, cmd.name);
      case "dedicate": {
        if (!cmd.on) { await setDedicated(null); return { ok: true, dedicatedWindowId: null }; }
        const win = await chrome.windows.getLastFocused();
        await setDedicated(win.id);
        return { ok: true, dedicatedWindowId: win.id };
      }
      case "set_label": {
        await chrome.storage.local.set({ label: cmd.label || "" });
        send({ type: "dedicated", on: dedicatedWindowId != null, windowId: dedicatedWindowId, label: cmd.label || "" });
        return { ok: true, label: cmd.label || "" };
      }
      case "snapshot":
        return await snapshotAll(await ensureTab());
      case "find": {
        const snap = await snapshotAll(await ensureTab());
        if (!snap.ok) return snap;
        const matches = findMatches(snap.elements, cmd.query, cmd.limit || 5);
        return { ok: matches.length > 0, query: cmd.query, matches, ...(matches.length ? {} : { error: "no_match" }) };
      }
      case "wait_for": {
        const tabId = await ensureTab();
        const timeoutMs = Math.min(cmd.timeoutMs || 15000, 55000);
        if (cmd.networkIdle) return await CDP.networkIdle(tabId, { idleMs: cmd.idleMs || 500, timeoutMs });
        if (cmd.url) {
          const t0 = Date.now();
          while (Date.now() - t0 < timeoutMs) {
            const tab = await chrome.tabs.get(tabId);
            if ((tab.url || "").includes(cmd.url) && tab.status === "complete") return { ok: true, url: tab.url, waitedMs: Date.now() - t0 };
            await new Promise(r => setTimeout(r, 200));
          }
          return { ok: false, error: "timeout" };
        }
        return await forwardToPage({ ...cmd, timeoutMs });
      }
      case "console":
        return await CDP.readConsole(await ensureTab(), cmd);
      case "network":
        return await CDP.readNetwork(await ensureTab(), cmd);
      case "click":
      case "type":
      case "read":
      case "paste":
      case "describe":
      case "read_page":
      case "tables":
      case "assert":
      case "click_sel":
      case "type_sel":
        return await forwardToPage(cmd);
      default:
        return { ok: false, error: "unknown_command", type: cmd.type };
    }
  } catch (e) {
    if (String(e).includes("no_target_tab")) {
      return { ok: false, error: "no_target_tab", hint: "no tab chosen: newtab <url>, use <tabId>, or dedicate a window" };
    }
    return { ok: false, error: "exception", detail: String(e) };
  }
}

// Heartbeat: keep the worker alive and the socket connected.
chrome.alarms.create("heartbeat", { periodInMinutes: 0.25 });
chrome.alarms.onAlarm.addListener((a) => {
  if (a.name !== "heartbeat") return;
  if (!socket || socket.readyState > WebSocket.OPEN) connect();
  else send({ type: "heartbeat" });
});

restoreDedication().finally(connect);
