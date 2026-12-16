// Mattdaemon Browser Agent - trusted input via the Chrome DevTools Protocol.
//
// Loaded into the service worker with importScripts. Synthetic DOM events from
// the content script are ignored by canvas apps (Google Sheets/Docs) and many
// React widgets; CDP input is indistinguishable from a real user, so mouse,
// keyboard, drag, scroll, screenshots, dialogs and file uploads go through here.
// Chrome shows its "is being debugged" banner while a tab is attached.
//
// Pure helpers (parseCombo) have no Chrome dependency so tests can run this
// file in a vm with a fake `chrome`.

const CDP = (() => {
  const MOD = { alt: 1, option: 1, opt: 1, ctrl: 2, control: 2, cmd: 4, meta: 4, command: 4, shift: 8 };

  const NAMED = {
    enter: { key: "Enter", code: "Enter", keyCode: 13, text: "\r" },
    return: { key: "Enter", code: "Enter", keyCode: 13, text: "\r" },
    tab: { key: "Tab", code: "Tab", keyCode: 9 },
    escape: { key: "Escape", code: "Escape", keyCode: 27 },
    esc: { key: "Escape", code: "Escape", keyCode: 27 },
    backspace: { key: "Backspace", code: "Backspace", keyCode: 8 },
    delete: { key: "Delete", code: "Delete", keyCode: 46 },
    space: { key: " ", code: "Space", keyCode: 32, text: " " },
    arrowup: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
    arrowdown: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
    arrowleft: { key: "ArrowLeft", code: "ArrowLeft", keyCode: 37 },
    arrowright: { key: "ArrowRight", code: "ArrowRight", keyCode: 39 },
    up: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
    down: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
    left: { key: "ArrowLeft", code: "ArrowLeft", keyCode: 37 },
    right: { key: "ArrowRight", code: "ArrowRight", keyCode: 39 },
    home: { key: "Home", code: "Home", keyCode: 36 },
    end: { key: "End", code: "End", keyCode: 35 },
    pageup: { key: "PageUp", code: "PageUp", keyCode: 33 },
    pagedown: { key: "PageDown", code: "PageDown", keyCode: 34 }
  };
  for (let i = 1; i <= 12; i++) NAMED["f" + i] = { key: "F" + i, code: "F" + i, keyCode: 111 + i };

  // On macOS, CDP key events do not trigger native Cmd shortcuts by themselves,
  // so the editing command is passed explicitly (same trick as Puppeteer).
  const MAC_COMMANDS = {
    "4+a": "selectAll", "4+c": "copy", "4+x": "cut", "4+v": "paste",
    "4+z": "undo", "12+z": "redo"
  };

  // "cmd+shift+v" -> { modifiers, key, code, keyCode, text?, commands? }
  function parseCombo(combo) {
    const parts = String(combo).split("+");
    let keyName = parts.pop();
    if (keyName === "" && parts.length) { parts.pop(); keyName = "+"; } // "cmd++"
    let modifiers = 0;
    for (const p of parts) {
      const m = MOD[p.toLowerCase()];
      if (m === undefined) throw new Error(`unknown_modifier:${p}`);
      modifiers |= m;
    }
    let def = NAMED[keyName.toLowerCase()];
    if (!def) {
      if (keyName.length !== 1) throw new Error(`unknown_key:${keyName}`);
      const ch = keyName;
      const upper = ch.toUpperCase();
      if (/[a-z]/i.test(ch)) {
        const key = (modifiers & 8) ? upper : ch.toLowerCase();
        def = { key, code: "Key" + upper, keyCode: upper.charCodeAt(0), text: key };
      } else if (/[0-9]/.test(ch)) {
        def = { key: ch, code: "Digit" + ch, keyCode: ch.charCodeAt(0), text: ch };
      } else {
        def = { key: ch, code: "", keyCode: 0, text: ch };
      }
    }
    const out = { modifiers, key: def.key, code: def.code, keyCode: def.keyCode };
    // Ctrl/Cmd/Alt chords are shortcuts, not text input.
    if (def.text !== undefined && !(modifiers & 7)) out.text = def.text;
    const command = MAC_COMMANDS[`${modifiers}+${keyName.toLowerCase()}`];
    if (command) out.commands = [command];
    return out;
  }

  // ---- debugger session per tab -------------------------------------------

  const attached = new Set();
  const dialogs = new Map();        // tabId -> { type, message, defaultPrompt, url }
  const dialogWaiters = new Map();  // tabId -> [resolve]
  const dragData = new Map();       // tabId -> intercepted drag data
  const consoleLog = new Map();     // tabId -> [{ level, text, ts }]  (ring buffer)
  const netLog = new Map();         // tabId -> [{ method, url, status, failed, ts }]
  const inflight = new Map();       // tabId -> Set(requestId)
  const BUFFER = 300;

  function push(map, tabId, entry) {
    const list = map.get(tabId) || [];
    list.push(entry);
    if (list.length > BUFFER) list.splice(0, list.length - BUFFER);
    map.set(tabId, list);
  }

  const send = (tabId, method, params = {}) => chrome.debugger.sendCommand({ tabId }, method, params);

  async function attach(tabId) {
    if (attached.has(tabId)) return;
    await chrome.debugger.attach({ tabId }, "1.3");
    attached.add(tabId);
    inflight.set(tabId, new Set());
    await send(tabId, "Page.enable");
    await send(tabId, "Runtime.enable");
    await send(tabId, "Network.enable");
  }

  async function detach(tabId) {
    if (!attached.has(tabId)) return;
    attached.delete(tabId);
    try { await chrome.debugger.detach({ tabId }); } catch {}
  }

  chrome.debugger.onDetach.addListener((src) => { attached.delete(src.tabId); });

  chrome.debugger.onEvent.addListener((src, method, params) => {
    const tabId = src.tabId;
    if (method === "Page.javascriptDialogOpening") {
      const d = { type: params.type, message: params.message, defaultPrompt: params.defaultPrompt, url: params.url };
      dialogs.set(tabId, d);
      for (const r of dialogWaiters.get(tabId) || []) r(d);
      dialogWaiters.delete(tabId);
    } else if (method === "Page.javascriptDialogClosed") {
      dialogs.delete(tabId);
    } else if (method === "Input.dragIntercepted") {
      dragData.set(tabId, params.data);
    } else if (method === "Runtime.consoleAPICalled") {
      const text = (params.args || []).map(a => a.value !== undefined ? String(a.value) : (a.description || a.type)).join(" ");
      push(consoleLog, tabId, { level: params.type, text: text.slice(0, 2000), ts: Date.now() });
    } else if (method === "Runtime.exceptionThrown") {
      const d = params.exceptionDetails || {};
      push(consoleLog, tabId, { level: "exception", text: (d.exception?.description || d.text || "").slice(0, 2000), ts: Date.now() });
    } else if (method === "Network.requestWillBeSent") {
      inflight.get(tabId)?.add(params.requestId);
      push(netLog, tabId, { id: params.requestId, method: params.request.method, url: params.request.url.slice(0, 500), type: params.type, ts: Date.now() });
    } else if (method === "Network.responseReceived") {
      const e = (netLog.get(tabId) || []).findLast(x => x.id === params.requestId);
      if (e) e.status = params.response.status;
    } else if (method === "Network.loadingFinished" || method === "Network.loadingFailed") {
      inflight.get(tabId)?.delete(params.requestId);
      if (method === "Network.loadingFailed") {
        const e = (netLog.get(tabId) || []).findLast(x => x.id === params.requestId);
        if (e) e.failed = params.errorText || true;
      }
    }
  });

  // Resolves when a dialog opens on this tab (used to unblock a click whose
  // content-script reply is stuck behind an alert/confirm).
  // The returned promise has .cancel() so callers that won the race don't
  // leave a waiter behind for every click.
  function nextDialog(tabId) {
    if (dialogs.has(tabId)) { const p = Promise.resolve(dialogs.get(tabId)); p.cancel = () => {}; return p; }
    let waiter;
    const p = new Promise((resolve) => {
      waiter = resolve;
      const list = dialogWaiters.get(tabId) || [];
      list.push(resolve);
      dialogWaiters.set(tabId, list);
    });
    p.cancel = () => {
      const list = (dialogWaiters.get(tabId) || []).filter(r => r !== waiter);
      if (list.length) dialogWaiters.set(tabId, list); else dialogWaiters.delete(tabId);
    };
    return p;
  }

  // ---- input ---------------------------------------------------------------

  async function key(tabId, combos) {
    await attach(tabId);
    for (const combo of combos) {
      const k = parseCombo(combo);
      const base = { modifiers: k.modifiers, key: k.key, code: k.code, windowsVirtualKeyCode: k.keyCode, nativeVirtualKeyCode: k.keyCode };
      await send(tabId, "Input.dispatchKeyEvent", {
        type: k.text !== undefined ? "keyDown" : "rawKeyDown", ...base,
        ...(k.text !== undefined ? { text: k.text, unmodifiedText: k.text } : {}),
        ...(k.commands ? { commands: k.commands } : {})
      });
      await send(tabId, "Input.dispatchKeyEvent", { type: "keyUp", ...base });
    }
    return { ok: true, keys: combos.length };
  }

  async function insertText(tabId, text) {
    await attach(tabId);
    await send(tabId, "Input.insertText", { text: String(text) });
    return { ok: true, chars: String(text).length };
  }

  async function mouseMove(tabId, x, y, buttons = 0) {
    await send(tabId, "Input.dispatchMouseEvent", { type: "mouseMoved", x, y, buttons, button: buttons ? "left" : "none" });
  }

  async function click(tabId, x, y, { button = "left", clickCount = 1, modifiers = 0 } = {}) {
    await attach(tabId);
    await mouseMove(tabId, x, y);
    // A click that opens alert/confirm blocks the renderer, so the release
    // event never acknowledges. Return as soon as the dialog shows instead.
    const work = (async () => {
      for (let i = 1; i <= clickCount; i++) {
        await send(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x, y, button, clickCount: i, modifiers });
        await send(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button, clickCount: i, modifiers });
      }
      return null;
    })();
    const opened = nextDialog(tabId);
    const dialog = await Promise.race([work, opened]);
    opened.cancel();
    return { ok: true, x, y, button, clickCount, ...(dialog ? { dialog } : {}) };
  }

  async function hover(tabId, x, y) {
    await attach(tabId);
    await mouseMove(tabId, x, y);
    return { ok: true, x, y };
  }

  // Works for both pointer-driven widgets (sliders, kanban libs) and native
  // HTML5 drag-and-drop: drags are intercepted and replayed as drag events.
  async function drag(tabId, from, to, steps = 12) {
    await attach(tabId);
    dragData.delete(tabId);
    await send(tabId, "Input.setInterceptDrags", { enabled: true });
    try {
      await mouseMove(tabId, from.x, from.y);
      await send(tabId, "Input.dispatchMouseEvent", { type: "mousePressed", x: from.x, y: from.y, button: "left", clickCount: 1 });
      for (let i = 1; i <= steps; i++) {
        const x = from.x + (to.x - from.x) * i / steps;
        const y = from.y + (to.y - from.y) * i / steps;
        await mouseMove(tabId, x, y, 1);
        if (dragData.has(tabId)) break;
      }
      const data = dragData.get(tabId);
      if (data) {
        for (const type of ["dragEnter", "dragOver", "drop"]) {
          await send(tabId, "Input.dispatchDragEvent", { type, x: to.x, y: to.y, data });
        }
      }
      await send(tabId, "Input.dispatchMouseEvent", { type: "mouseReleased", x: to.x, y: to.y, button: "left", clickCount: 1 });
      return { ok: true, from, to, html5: !!data };
    } finally {
      dragData.delete(tabId);
      await send(tabId, "Input.setInterceptDrags", { enabled: false }).catch(() => {});
    }
  }

  async function scroll(tabId, x, y, dx, dy) {
    await attach(tabId);
    await send(tabId, "Input.dispatchMouseEvent", { type: "mouseWheel", x, y, deltaX: dx, deltaY: dy });
    return { ok: true, dx, dy };
  }

  // ---- page ----------------------------------------------------------------

  // clip is in page (document) CSS pixels; full captures the whole document.
  async function screenshot(tabId, { full = false, clip = null } = {}) {
    await attach(tabId);
    const params = { format: "png" };
    if (full) {
      const m = await send(tabId, "Page.getLayoutMetrics");
      const size = m.cssContentSize || m.contentSize;
      params.captureBeyondViewport = true;
      params.clip = { x: 0, y: 0, width: Math.ceil(size.width), height: Math.ceil(size.height), scale: 1 };
    } else if (clip) {
      params.captureBeyondViewport = true;
      params.clip = { ...clip, scale: 1 };
    }
    const r = await send(tabId, "Page.captureScreenshot", params);
    return { ok: true, dataUrl: "data:image/png;base64," + r.data };
  }

  async function handleDialog(tabId, accept, promptText) {
    await attach(tabId);
    const d = dialogs.get(tabId);
    if (!d) return { ok: false, error: "no_dialog_open" };
    await send(tabId, "Page.handleJavaScriptDialog", { accept: !!accept, ...(promptText !== undefined ? { promptText } : {}) });
    dialogs.delete(tabId);
    return { ok: true, handled: d, accepted: !!accept };
  }

  function openDialog(tabId) { return dialogs.get(tabId) || null; }

  // Drop local files onto a drag-and-drop zone (Drive, media libraries, Canva)
  // as if dragged in from Finder.
  async function dropFiles(tabId, x, y, files) {
    await attach(tabId);
    const data = { items: [], files, dragOperationsMask: 1 };
    for (const type of ["dragEnter", "dragOver", "drop"]) {
      await send(tabId, "Input.dispatchDragEvent", { type, x, y, data });
    }
    return { ok: true, dropped: files.length, x, y };
  }

  async function printPdf(tabId, { landscape = false } = {}) {
    await attach(tabId);
    const r = await send(tabId, "Page.printToPDF", { landscape, printBackground: true, preferCSSPageSize: true });
    return { ok: true, dataUrl: "data:application/pdf;base64," + r.data };
  }

  // Sets files on an <input type=file> (matched by CSS selector) with no OS
  // file picker. Paths are on the machine running Chrome.
  async function setFiles(tabId, selector, files) {
    await attach(tabId);
    const doc = await send(tabId, "DOM.getDocument", { depth: 0 });
    const { nodeId } = await send(tabId, "DOM.querySelector", { nodeId: doc.root.nodeId, selector });
    if (!nodeId) return { ok: false, error: "input_not_found" };
    await send(tabId, "DOM.setFileInputFiles", { nodeId, files });
    return { ok: true, files: files.length };
  }

  // ---- observation --------------------------------------------------------

  async function readConsole(tabId, { pattern, clear } = {}) {
    await attach(tabId);
    const re = pattern ? new RegExp(pattern, "i") : null;
    const list = (consoleLog.get(tabId) || []).filter(e => !re || re.test(e.text) || re.test(e.level));
    if (clear) consoleLog.delete(tabId);
    return { ok: true, count: list.length, messages: list.slice(-100) };
  }

  async function readNetwork(tabId, { pattern, clear } = {}) {
    await attach(tabId);
    const re = pattern ? new RegExp(pattern, "i") : null;
    const list = (netLog.get(tabId) || []).filter(e => !re || re.test(e.url) || re.test(e.method));
    if (clear) netLog.delete(tabId);
    return { ok: true, count: list.length, requests: list.slice(-100).map(({ id, ...e }) => e) };
  }

  // Resolves once no request has been in flight for idleMs.
  async function networkIdle(tabId, { idleMs = 500, timeoutMs = 15000 } = {}) {
    await attach(tabId);
    const t0 = Date.now();
    let quietSince = Date.now();
    while (Date.now() - t0 < timeoutMs) {
      if ((inflight.get(tabId)?.size || 0) > 0) quietSince = Date.now();
      else if (Date.now() - quietSince >= idleMs) return { ok: true, waitedMs: Date.now() - t0 };
      await new Promise(r => setTimeout(r, 100));
    }
    return { ok: false, error: "timeout", inflight: inflight.get(tabId)?.size || 0 };
  }

  return {
    readConsole, readNetwork, networkIdle,
    parseCombo, attach, detach, isAttached: (t) => attached.has(t),
    key, insertText, click, hover, drag, scroll,
    screenshot, handleDialog, openDialog, nextDialog, setFiles, dropFiles, printPdf
  };
})();

self.CDP = CDP;
