// Mattdaemon Browser Agent - offscreen document for the system clipboard.
//
// MV3 service workers have no DOM, so clipboard reads/writes happen here with
// execCommand (navigator.clipboard needs a focused page, which this never is).

const ta = document.getElementById("t");
const box = document.getElementById("h");

function readClipboard() {
  ta.value = "";
  ta.focus();
  document.execCommand("paste");
  const text = ta.value;
  box.innerHTML = "";
  box.focus();
  document.execCommand("paste");
  const html = box.innerHTML;
  return { ok: true, text, html: html && html !== text ? html : undefined };
}

function writeClipboard(text, html) {
  const onCopy = (e) => {
    e.preventDefault();
    e.clipboardData.setData("text/plain", text ?? "");
    if (html) e.clipboardData.setData("text/html", html);
  };
  document.addEventListener("copy", onCopy, { once: true });
  ta.value = text ?? "";
  ta.select();
  const ok = document.execCommand("copy");
  return { ok, chars: (text ?? "").length, html: !!html };
}

chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg?.target !== "offscreen") return;
  if (msg.op === "read") reply(readClipboard());
  else if (msg.op === "write") reply(writeClipboard(msg.text, msg.html));
  else reply({ ok: false, error: "unknown_op" });
});
