#!/usr/bin/env python3
"""The engine only takes orders from its own pages (and from no page at all).

Loopback is the only boundary the engine has, and a browser will send a request
to 127.0.0.1 from any web page. Before this, every reply carried
`Access-Control-Allow-Origin: *` and POSTs ignored Content-Type, so any site
could skip an update, type into a shell, or read a terminal's output. This
proves, against the real server on a scratch tmux socket:

  a cross-origin POST to /api/update/skip and /api/terminal/input is refused
  (403) and changes nothing: no version saved, no keystroke in the shell,
  the same for a DNS-rebound page, an Origin of `null`, another local port,
  and a no-Origin request the browser marks cross-site,
  a POST that is not application/json is refused (415),
  GETs that do something (stream, window port) get the same check,
  no reply carries Access-Control-Allow-Origin,
  the app's own calls still pass: same origin, localhost, a pop-out's own port,
  and the native app / curl (no Origin),
  and in a real browser (Chromium and WebKit, the engine under WKWebView) a page
  on another origin cannot do either, while the app's own page and a pop-out
  page can.

Run: python3 test_security.py
"""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import testenv  # noqa: E402
SOCKET = testenv.isolate("security")         # never the live -L mlsterm
TMP = tempfile.mkdtemp(prefix="mts-security-")
os.environ["TERMINAL_HOME"] = TMP

import server  # noqa: E402
import setup  # noqa: E402
import updater  # noqa: E402

passed = failed = 0


def check(cond, label):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {label}")
    else:
        failed += 1
        print(f"  ✗ {label}")


def call(port, method, path, body=None, headers=None, read=True):
    """(status, headers, json-or-bytes). Headers are sent exactly as given."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    hdrs = dict(headers or {})
    skip_host = "Host" in hdrs
    conn.putrequest(method, path, skip_host=skip_host, skip_accept_encoding=True)
    data = body.encode() if isinstance(body, str) else body
    for k, v in hdrs.items():
        conn.putheader(k, v)
    if data is not None:
        conn.putheader("Content-Length", str(len(data)))
    conn.endheaders(data)
    r = conn.getresponse()
    raw = r.read() if read else b""
    out = raw
    try:
        out = json.loads(raw) if raw else {}
    except ValueError:
        pass
    h = {k.lower(): v for k, v in r.getheaders()}
    conn.close()
    return r.status, h, out


def skipped():
    return updater._load_state().get("skipped")


def offer(version):
    """Make `version` the release on offer. A skip is only accepted for that
    one (updater.skip_version), so each probe offers its version first: a
    refusal below is then down to the origin or content type, nothing else."""
    updater._check_cache.update(at=time.time(), error=None, release={"version": version})


def main():
    setup.save_config({"setupComplete": True, "home": TMP})
    tm = server._import_manager()
    tm.START_DIR = TMP
    if tm.TMUX_SOCKET != SOCKET:
        print(f"FAIL: refusing to run against socket {tm.TMUX_SOCKET}")
        return 1
    if not tm._tmux_available():
        print("SKIP: no tmux")
        return 0

    httpd = server._make_server(0)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    own = "http://127.0.0.1:%d" % port
    evil = "https://evil.example"
    JSON = {"Content-Type": "application/json"}

    def pane(sid):
        return tm._tmux("capture-pane", "-p", "-t", tm._sname(sid)).stdout or ""

    def wait_for(sid, text, secs=8):
        end = time.time() + secs
        while time.time() < end:
            if text in pane(sid):
                return True
            time.sleep(0.2)
        return False

    sid = None
    try:
        print("\nUPDATE SKIP FROM ANOTHER SITE")
        offer("6.6.6")
        st, h, body = call(port, "POST", "/api/update/skip", '{"version":"6.6.6"}',
                           {"Origin": evil, "Content-Type": "text/plain"})
        check(st == 403, f"the audit's repro (text/plain, evil Origin) is refused ({st})")
        st, *_ = call(port, "POST", "/api/update/skip", '{"version":"6.6.6"}',
                      {"Origin": evil, **JSON})
        check(st == 403, f"and so is the same with a JSON content type ({st})")
        for origin, label in (("null", "an Origin of null (sandboxed frame, file://)"),
                              ("http://127.0.0.1:1", "another port on this Mac"),
                              ("http://127.0.0.1.evil.example:%d" % port, "a look-alike host")):
            st, *_ = call(port, "POST", "/api/update/skip", '{"version":"6.6.6"}',
                          {"Origin": origin, **JSON})
            check(st == 403, f"{label} is refused ({st})")
        st, *_ = call(port, "POST", "/api/update/skip", '{"version":"6.6.6"}',
                      {"Host": "evil.example:%d" % port,
                       "Origin": "http://evil.example:%d" % port, **JSON})
        check(st == 403, f"a DNS-rebound page (its own Host and Origin) is refused ({st})")
        st, *_ = call(port, "POST", "/api/update/skip", '{"version":"6.6.6"}',
                      {"Sec-Fetch-Site": "cross-site", **JSON})
        check(st == 403, f"no Origin but marked cross-site by the browser is refused ({st})")
        st, *_ = call(port, "POST", "/api/update/skip", '{"version":"6.6.6"}',
                      {"Referer": "https://evil.example/page", **JSON})
        check(st == 403, f"no Origin, no Sec-Fetch-Site, but a foreign Referer is refused ({st})")
        st, *_ = call(port, "POST", "/api/update/skip", '{"version":"6.6.6"}',
                      {"Referer": "http://127.0.0.1:1/x", **JSON})
        check(st == 403, f"and so is a Referer from another local port ({st})")
        check(skipped() != "6.6.6", f"and none of them saved anything (skipped={skipped()!r})")

        print("\nUPDATE SKIP FROM THE APP")
        offer("7.7.7")
        st, h, body = call(port, "POST", "/api/update/skip", '{"version":"7.7.7"}',
                           {"Origin": own, "Sec-Fetch-Site": "same-origin", **JSON})
        check(st == 200 and body.get("ok") and skipped() == "7.7.7",
              f"the app's own page skips a version ({st}, skipped={skipped()!r})")
        check("access-control-allow-origin" not in h,
              "and the reply carries no Access-Control-Allow-Origin")
        offer("7.7.8")
        st, _, body = call(port, "POST", "/api/update/skip", '{"version":"7.7.8"}',
                           {"Origin": "http://localhost:%d" % port, **JSON})
        check(st == 200 and skipped() == "7.7.8", f"so does the page opened as localhost ({st})")
        offer("7.7.85")
        st, _, body = call(port, "POST", "/api/update/skip", '{"version":"7.7.85"}',
                           {"Referer": own + "/", **JSON})
        check(st == 200 and skipped() == "7.7.85",
              f"a Referer of the app's own page alone is fine ({st})")
        offer("7.7.9")
        st, _, body = call(port, "POST", "/api/update/skip", '{"version":"7.7.9"}', JSON)
        check(st == 200 and skipped() == "7.7.9",
              f"and the native app / curl, which send no Origin ({st})")
        offer("5.5.5")
        st, _, body = call(port, "POST", "/api/update/skip", '{"version":"5.5.5"}',
                           {"Content-Type": "text/plain"})
        check(st == 415 and skipped() == "7.7.9",
              f"but not as text/plain, even with no Origin ({st})")
        st, *_ = call(port, "POST", "/api/update/skip", "version=5.5.5",
                      {"Content-Type": "application/x-www-form-urlencoded"})
        check(st == 415, f"nor as an HTML form post ({st})")
        st, _, body = call(port, "POST", "/api/update/skip", '{"version":"8.8.8"}', JSON)
        check(st == 200 and not body.get("ok") and skipped() == "7.7.9",
              f"and the app's own page cannot skip a version that is not on offer ({body})")

        print("\nTYPING INTO A SHELL")
        st, _, body = call(port, "POST", "/api/terminal/start",
                           json.dumps({"name": "sectest", "autostart": False}),
                           {"Origin": own, **JSON})
        check(st == 200 and body.get("ok"), f"the app starts a shell ({st})")
        sid = body["session"]["id"]
        time.sleep(0.8)
        for hdrs, label in (({"Origin": evil, "Content-Type": "text/plain"}, "text/plain"),
                            ({"Origin": evil, **JSON}, "JSON"),
                            ({"Sec-Fetch-Site": "cross-site", **JSON}, "no Origin, cross-site")):
            st, *_ = call(port, "POST", "/api/terminal/input",
                          json.dumps({"sid": sid, "data": "echo evil-token-x\n"}), hdrs)
            check(st == 403, f"a cross-origin keystroke ({label}) is refused ({st})")
        st, *_ = call(port, "POST", "/api/terminal/input",
                      json.dumps({"sid": sid, "data": "echo evil-token-x\n"}),
                      {"Content-Type": "text/plain"})
        check(st == 415, f"and a text/plain one with no Origin ({st})")
        time.sleep(1.0)
        check("evil-token" not in pane(sid), "nothing of them reached the shell")
        st, _, body = call(port, "POST", "/api/terminal/input",
                           json.dumps({"sid": sid, "data": "echo own-token-$((40+2))\n"}),
                           {"Origin": own, **JSON})
        check(st == 200 and body.get("ok") and wait_for(sid, "own-token-42"),
              f"the app's own keystroke lands ({st})")

        print("\nA POP-OUT WINDOW ON A PORT OF ITS OWN")
        st, _, body = call(port, "GET", "/api/window/port?sid=" + sid,
                           headers={"Sec-Fetch-Site": "same-origin"})
        pop = body.get("port") if st == 200 else None
        check(bool(pop) and pop != port, f"the app gets a pop-out port ({pop})")
        st, _, body = call(pop, "POST", "/api/terminal/input",
                           json.dumps({"sid": sid, "data": "echo pop-token-$((50+5))\n"}),
                           {"Origin": "http://127.0.0.1:%d" % pop, **JSON})
        check(st == 200 and wait_for(sid, "pop-token-55"),
              f"the pop-out page types into its shell ({st})")
        st, *_ = call(port, "POST", "/api/update/ack", "{}",
                      {"Origin": "http://127.0.0.1:%d" % pop, **JSON})
        check(st == 200, f"and its origin counts as the app's on the main port too ({st})")

        print("\nGETS THAT DO SOMETHING")
        st, *_ = call(port, "GET", "/api/window/port?sid=zzz", headers={"Origin": evil})
        check(st == 403, f"a window port asked for by another site is refused ({st})")
        st, *_ = call(port, "GET", "/api/window/port?sid=zzz",
                      headers={"Sec-Fetch-Site": "cross-site"})
        check(st == 403, f"also with no Origin when the browser says cross-site ({st})")
        st, *_ = call(port, "GET", "/api/window/port?sid=zzz",
                      headers={"Sec-Fetch-Site": "same-site",
                               "Referer": "http://127.0.0.1:1/x"})
        check(st == 403, f"and from a page on another local port ({st})")
        st, *_ = call(port, "GET", "/api/terminal/stream?sid=" + sid,
                      headers={"Sec-Fetch-Site": "cross-site"})
        check(st == 403, f"another site cannot open a shell's output stream ({st})")
        st, *_ = call(port, "GET", "/api/terminal/stream", headers={"Origin": evil})
        check(st == 403, f"nor start a fresh shell through the stream ({st})")
        st, h, _ = call(port, "GET", "/api/terminal/stream-multi?sids=" + sid, read=False,
                        headers={"Sec-Fetch-Site": "same-origin"})
        check(st == 200 and h.get("content-type", "").startswith("text/event-stream")
              and "access-control-allow-origin" not in h,
              f"the app's own stream opens, with no Access-Control-Allow-Origin ({st})")
        st, h, _ = call(port, "GET", "/api/terminal/sessions",
                        headers={"Sec-Fetch-Site": "cross-site"})
        check(st == 200 and "access-control-allow-origin" not in h,
              "a plain read answers, but without ACAO a foreign page cannot read it")
        st, *_ = call(port, "GET", "/api/terminal/sessions",
                      headers={"Host": "evil.example:%d" % port})
        check(st == 403, f"and a DNS-rebound page cannot read it either ({st})")

        browser_checks(port, pop, sid, wait_for, pane)
    finally:
        if sid:
            try:
                tm.stop_session(sid)
            except Exception:
                pass
        httpd.shutdown()
        tm._tmux("kill-server")

    print(f"\nAll {passed} checks passed." if not failed
          else f"\n{failed} of {passed + failed} checks FAILED.")
    return 1 if failed else 0


def _chromium():
    """Whatever Chromium this Mac already has (as test_focus finds it, without
    importing test_focus, which would re-isolate this process)."""
    import glob
    for pat in ("~/Library/Caches/ms-playwright/chromium_headless_shell-*/"
                "chrome-headless-shell-mac-*/chrome-headless-shell",
                "~/Library/Caches/ms-playwright/chromium-*/"
                "chrome-mac*/Chromium.app/Contents/MacOS/Chromium"):
        hits = sorted(glob.glob(os.path.expanduser(pat)))
        if hits:
            return hits[-1]
    return ""


class _EvilPage(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b"<!doctype html><title>elsewhere</title><p>another site</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# What a hostile page would try: a "simple" request needs no preflight, so it is
# sent; a JSON one needs a preflight the engine does not answer, so it is not.
_ATTACK_JS = """async ([target, sid, ver, tok]) => {
  const out = [];
  const tries = [
    ['/api/update/skip', {version: ver}],
    ['/api/terminal/input', {sid, data: 'echo ' + tok + '\\n'}],
  ];
  for (const [path, obj] of tries) {
    for (const mode of ['simple', 'json']) {
      try {
        const init = {method: 'POST', body: JSON.stringify(obj)};
        if (mode === 'simple') { init.mode = 'no-cors'; init.headers = {'Content-Type': 'text/plain'}; }
        else init.headers = {'Content-Type': 'application/json'};
        const r = await fetch(target + path, init);
        out.push(path + ' ' + mode + ' ' + r.type + ' ' + r.status);
      } catch (e) { out.push(path + ' ' + mode + ' blocked'); }
    }
  }
  try { const r = await fetch(target + '/api/terminal/sessions'); await r.json(); out.push('read ok'); }
  catch (e) { out.push('read blocked'); }
  return out;
}"""

# The app's own page making the same calls the UI makes (relative URLs).
_OWN_JS = """async ([sid, ver, tok]) => {
  const j = (p, o) => fetch(p, {method: 'POST', headers: {'Content-Type': 'application/json'},
                                body: JSON.stringify(o)}).then(r => r.status);
  return [await j('/api/update/skip', {version: ver}),
          await j('/api/terminal/input', {sid, data: 'echo ' + tok + '\\n'}),
          await fetch('/api/terminal/clipdebug', {method: 'POST', keepalive: true,
              headers: {'Content-Type': 'application/json'}, body: '{"step":"t"}'}).then(r => r.status)];
}"""


def browser_checks(port, pop, sid, wait_for, pane):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("\nBROWSER: SKIP (python playwright not installed)")
        return

    evil_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _EvilPage)
    threading.Thread(target=evil_httpd.serve_forever, daemon=True).start()
    # localhost and 127.0.0.1 are different sites, so this page is cross-site
    # to the engine, the way a page on the open web is.
    evil_base = "http://localhost:%d/" % evil_httpd.server_address[1]
    target = "http://127.0.0.1:%d" % port
    try:
        with sync_playwright() as p:
            engines = [("chromium", lambda: p.chromium.launch(
                           executable_path=_chromium() or None, headless=True))]
            engines.append(("webkit", lambda: p.webkit.launch(headless=True)))
            for n, (name, launch) in enumerate(engines):
                try:
                    browser = launch()
                except Exception as e:
                    print(f"\nBROWSER {name}: SKIP ({str(e).splitlines()[0][:80]})")
                    continue
                print(f"\nIN A REAL BROWSER: {name}")
                try:
                    page = browser.new_page()
                    page.goto(evil_base)
                    before = updater._load_state().get("skipped")
                    offer("4.4.%d" % n)
                    tok = "browser-evil-%d" % n
                    out = page.evaluate(_ATTACK_JS, [target, sid, "4.4.%d" % n, tok])
                    time.sleep(1.0)
                    check(updater._load_state().get("skipped") == before,
                          f"a page on another site cannot skip an update ({out[:2]})")
                    check(tok not in pane(sid),
                          f"nor type into a shell ({out[2:4]})")
                    check(out[-1] == "read blocked",
                          f"nor read the session list ({out[-1]})")

                    page.goto(target + "/")
                    offer("3.3.%d" % n)
                    tok = "browser-own-%d-ok" % n
                    res = page.evaluate(_OWN_JS, [sid, "3.3.%d" % n, tok])
                    check(res == [200, 200, 200] and wait_for(sid, tok)
                          and updater._load_state().get("skipped") == "3.3.%d" % n,
                          f"the app's own page skips, types and logs a copy ({res})")

                    page.goto("http://127.0.0.1:%d/?solo=%s" % (pop, sid))
                    offer("3.4.%d" % n)
                    tok = "browser-pop-%d-ok" % n
                    res = page.evaluate(_OWN_JS, [sid, "3.4.%d" % n, tok])
                    check(res == [200, 200, 200] and wait_for(sid, tok),
                          f"and so does a pop-out window on its own port ({res})")
                finally:
                    browser.close()
    finally:
        evil_httpd.shutdown()


if __name__ == "__main__":
    testenv.exit(main())
