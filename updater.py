"""In-app updates from GitHub Releases.

The app asks GitHub for the latest release, and when it is newer than what is
running it offers it: version, release notes, "Update now". Saying yes:

  1. downloads the release zip,
  2. checks it is the file GitHub says it is (the SHA-256 GitHub publishes for
     every release asset),
  3. checks it is signed by the SAME certificate as the app that is running -
     the one check that says who made it, not just that it arrived intact,
  4. hands over to a small detached script that quits the app, swaps the
     bundle, and starts the new one. If anything in the swap fails, the old
     bundle goes straight back and is started instead.

Sessions survive because they never lived in the app: they are tmux sessions,
and quitting the app only drops the window onto them.

Step 3 is why updates only work for a copy installed from a release (or built
on the Mac that signs releases). A copy built and signed somewhere else has a
different certificate, so no release can satisfy it, and it is told to update
by hand instead. An ad-hoc signed copy has no certificate at all, so the same.

Everything here is best-effort: no network, no releases, a running-from-source
checkout - all of them answer "nothing to do" rather than raising.
"""
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))

REPO = "Sivertsen0007/Mattdaemon"
ASSET_NAME = "Mattdaemon-macOS-arm64.zip"
# How the daily check works: the page asks for the status every hour, and the
# engine only goes to GitHub when its answer is older than CHECK_TTL. The TTL
# is a little under a day ON PURPOSE. It used to be exactly 24 h with the page
# asking every 24 h, and since the page's timer started a few seconds before
# the first answer was cached, each tick found an answer just short of 24 h
# old, kept it, and the real check only happened every 48 h.
CHECK_TTL = 23 * 3600
PAGE_TICK = 3600              # how often the page asks (index.html uses this)
SKIP_TTL = 7 * 24 * 3600      # a skipped version is offered again after a week
HTTP_TIMEOUT = 15

_now = time.time              # tests move the clock by replacing this


def _feed_url():
    return (os.environ.get("MATTDAEMON_UPDATE_FEED")
            or "https://api.github.com/repos/%s/releases/latest" % REPO)


# ── where things are ───────────────────────────────────────────────────────

def updates_dir():
    """Downloads, the swap script, its log and a little state, per user."""
    override = os.environ.get("MATTDAEMON_UPDATES_DIR")
    if override:
        base = override
    else:
        import setup  # sibling module; keeps one idea of "the config folder"
        base = os.path.join(os.path.dirname(setup.user_config_path()), "updates")
    os.makedirs(base, exist_ok=True)
    return base


def current_version():
    """VERSION next to this file - the repo root, or the bundle's Resources."""
    try:
        with open(os.path.join(HERE, "VERSION")) as f:
            return f.read().strip() or "0.0.0"
    except OSError:
        return "0.0.0"


def app_bundle_path():
    """The .app this engine runs inside, or None when running from source."""
    override = os.environ.get("MATTDAEMON_APP_PATH")
    if override:
        return override
    resources = HERE
    contents = os.path.dirname(resources)
    app = os.path.dirname(contents)
    if (os.path.basename(resources) == "Resources"
            and os.path.basename(contents) == "Contents"
            and app.endswith(".app")):
        return app
    return None


def parse_version(v):
    """'v0.2.10' -> (0, 2, 10); anything else -> None. ASCII digits only:
    \\d would also take other scripts' digits (int() reads them as well)."""
    m = re.match(r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)$", (v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def is_newer(candidate, current):
    a, b = parse_version(candidate), parse_version(current)
    return bool(a and b and a > b)


# ── small persisted state (skipped version, "you were just updated") ───────

def _state_path():
    return os.path.join(updates_dir(), "state.json")


def _load_state():
    try:
        with open(_state_path()) as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(data):
    tmp = _state_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, _state_path())


def skip_version(version):
    """Stop offering `version` on its own for SKIP_TTL. Only the release the
    engine actually found can be skipped: anything else (a typo, an old
    version, a string from somewhere else) is refused and nothing is stored."""
    v = (version or "").strip().lstrip("v")
    if not parse_version(v):
        return {"ok": False, "error": "that is not a version number"}
    with _lock:
        rel = _check_cache["release"]
    if not rel or rel.get("version") != v or not is_newer(v, current_version()):
        return {"ok": False, "error": "%s is not the update on offer" % v}
    st = _load_state()
    st["skipped"] = v
    st["skippedAt"] = _now()
    _save_state(st)
    return {"ok": True, "version": v, "until": st["skippedAt"] + SKIP_TTL}


def _skip_active(st, version):
    """True while `version` is skipped and the week is not up. A skip stored
    by an older copy has no time on it: that one counts as expired, so a
    version skipped long ago is offered again."""
    if not version or st.get("skipped") != version:
        return False
    at = st.get("skippedAt")
    if not isinstance(at, (int, float)):
        return False
    # A time in the future (a clock that jumped, a hand-edited file) must not
    # make a skip last longer: it counts as expired.
    return 0 <= _now() - at < SKIP_TTL


def ack_updated():
    """The page has shown "updated to" / "the update failed": forget both."""
    st = _load_state()
    st.pop("justUpdated", None)
    _save_state(st)
    try:
        os.remove(_result_path())
    except OSError:
        pass
    return {"ok": True}


# ── what the last swap did ─────────────────────────────────────────────────
# The swap script runs after the engine has gone, so it cannot tell the page
# anything directly. It leaves result.json behind; the engine that starts next
# (the new app, or the old one put back) reads it, and the page shows it.

def _result_path():
    return os.path.join(updates_dir(), "result.json")


def _log_tail(lines=8):
    """The lines update.log has about the LAST swap: from its dated first line
    ("2026-11-27 12:00:00 update: ...") on, at most `lines` of them."""
    try:
        with open(os.path.join(updates_dir(), "update.log"), errors="replace") as f:
            got = [l.rstrip("\n") for l in f.readlines()]
    except OSError:
        return []
    start = 0
    for i, l in enumerate(got):
        if re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d (update|rollback): ", l):
            start = i
    return got[start:][-lines:]


def last_result():
    """{"ok", "kind", "version", "from", "message", "at", "log"} or None."""
    try:
        with open(_result_path()) as f:
            res = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(res, dict):
        return None
    res["ok"] = bool(res.get("ok"))
    if not res["ok"]:
        res["log"] = _log_tail()
    return res


# ── going back ─────────────────────────────────────────────────────────────

def _backup_path():
    return os.path.join(updates_dir(), "Mattdaemon-previous.app")


def _bundle_version(app):
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f).get("CFBundleShortVersionString")
    except Exception:
        return None


_rb_verified = {}      # fingerprint -> reason or None


def _fingerprint(app):
    """What changes when a bundle's content or signature changes: Info.plist,
    the main executable and the seal (_CodeSignature/CodeResources)."""
    out = [app]
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            exe = plistlib.load(f).get("CFBundleExecutable") or ""
    except Exception:
        exe = ""
    for rel in ("Contents/Info.plist", "Contents/MacOS/" + exe,
                "Contents/_CodeSignature/CodeResources"):
        try:
            st = os.stat(os.path.join(app, rel))
            out.append((rel, st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            out.append((rel, None))
    return tuple(out)


def _rollback_problem(rb, app):
    """verify_bundle for the kept copy against the running one. Remembered
    while neither bundle has changed (a deep codesign check of a whole app is
    too slow for every status); rollback() always checks afresh."""
    key = (_fingerprint(rb["path"]), _fingerprint(app or ""), rb["version"])
    if key not in _rb_verified:
        _rb_verified.clear()
        why = verify_bundle(rb["path"], app, expect_version=rb["version"])
        _rb_verified[key] = why.replace("the download", "the previous copy") if why else None
    return _rb_verified[key]


def rollback_info():
    """The copy an update replaced, if it is still kept: {"version", "path",
    "direction"} - "back" to an older version, "forward" to a newer one."""
    bak = _backup_path()
    if not os.path.isdir(bak):
        return None
    v = _bundle_version(bak)
    if not v or not parse_version(v):
        return None
    return {"version": v, "path": bak,
            "direction": "forward" if is_newer(v, current_version()) else "back"}


# ── checking ───────────────────────────────────────────────────────────────

_lock = threading.Lock()
BUSY = ("downloading", "verifying", "installing")
_check_cache = {"at": 0.0, "release": None, "error": None}
_job = {"phase": "idle", "progress": 0, "error": None, "version": None}


def _http_get(url, timeout=HTTP_TIMEOUT, accept="application/vnd.github+json"):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mattdaemon-updater",
        "Accept": accept,
    })
    return urllib.request.urlopen(req, timeout=timeout)


def _open_download(rel, timeout=60, attempts=3, pause=2.0):
    """Open the release zip. GitHub serves it two ways: the API asset route
    (api.github.com) and the browser link (github.com). When one host has a
    bad moment (a 504, a dropped connection) the other usually still works,
    so try both, a few rounds, before giving up. 4xx answers other than 429
    will not get better by asking again, so those stop at once."""
    routes = []
    if rel.get("api_url"):
        routes.append((rel["api_url"], "application/octet-stream"))
    if rel.get("url"):
        routes.append((rel["url"], "application/octet-stream"))
    last = None
    for n in range(attempts):
        for url, accept in routes:
            try:
                return _http_get(url, timeout=timeout, accept=accept)
            except urllib.error.HTTPError as e:
                last = e
                if 400 <= e.code < 500 and e.code != 429:
                    raise
            except (urllib.error.URLError, OSError) as e:
                last = e
        if n + 1 < attempts:
            time.sleep(pause * (n + 1))
    raise last or RuntimeError("the release has no download link")


def _fetch_latest():
    """The latest published release with our zip on it, or None."""
    try:
        with _http_get(_feed_url()) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:          # no releases yet
            return None, None
        return None, "GitHub answered %d" % e.code
    except Exception as e:
        return None, "could not reach GitHub (%s)" % e.__class__.__name__
    # GitHub WAS reached; what it sent is not a release (a captive portal, a
    # proxy's error page, a truncated answer). "Could not reach" would send the
    # user off checking their network, so say what happened, and keep the
    # technical detail for the engine log rather than the screen.
    try:
        rel = json.loads(body.decode("utf-8"))
    except Exception as e:
        sys.stderr.write("[updater] the feed answer is not JSON (%s), first bytes %r\n"
                         % (e.__class__.__name__, body[:80]))
        return None, "the update server sent something unexpected"
    if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
        return None, None
    parsed = parse_version(rel.get("tag_name") or "")
    if not parsed:
        return None, None
    version = "%d.%d.%d" % parsed      # " v0.4.0\n" is stored as "0.4.0"
    assets = rel.get("assets") or []
    zip_asset = next((a for a in assets if a.get("name") == ASSET_NAME), None)
    if not zip_asset:
        return None, None
    sha = None
    digest = zip_asset.get("digest") or ""
    if digest.startswith("sha256:"):
        sha = digest[len("sha256:"):].lower()
    if not sha:
        # Older GitHub answers have no digest; a sidecar file does the same job.
        side = next((a for a in assets if a.get("name") == ASSET_NAME + ".sha256"), None)
        if side:
            try:
                with _http_get(side["browser_download_url"]) as r:
                    sha = r.read().decode("utf-8").split()[0].lower()
            except Exception:
                sha = None
    return {
        "version": version,
        "notes": (rel.get("body") or "").strip(),
        "url": zip_asset.get("browser_download_url"),
        "api_url": zip_asset.get("url"),
        "size": int(zip_asset.get("size") or 0),
        "sha256": sha,
        "page": rel.get("html_url") or "https://github.com/%s/releases/latest" % REPO,
        "published": rel.get("published_at"),
    }, None


def _cannot_install_reason():
    """Why this copy cannot update itself, or None if it can."""
    app = app_bundle_path()
    if not app:
        return "running from source - update with git pull"
    if not os.access(os.path.dirname(app), os.W_OK):
        return "no permission to replace %s" % app
    req = _designated_requirement(app)
    if not req:
        return "this copy is not signed, so a download cannot be checked against it"
    if "cdhash" in req:
        return "this copy is ad-hoc signed, so a download cannot be checked against it"
    return None


def check_due():
    """True when the cached answer is old enough to ask GitHub again."""
    with _lock:
        return _now() - _check_cache["at"] >= CHECK_TTL


def status(force=False, cached=False):
    """What the page needs: running version, latest, whether to offer it.

    `cached` never goes to the network (the version label and the first paint
    of Settings use it, so they are instant); `force` always does."""
    with _lock:
        busy = _job["phase"] in BUSY
    if not cached and (force or check_due()) and not busy:
        rel, err = _fetch_latest()
        with _lock:
            _check_cache.update(at=_now(), release=rel, error=err)
    with _lock:
        rel = _check_cache["release"]
        err = _check_cache["error"]
        job = dict(_job)
    cur = current_version()
    st = _load_state()
    available = bool(rel and is_newer(rel["version"], cur))
    skipped = bool(available and _skip_active(st, rel["version"]))
    out = {
        "ok": True,
        "current": cur,
        "latest": rel["version"] if rel else None,
        "available": available,
        "skipped": skipped,
        "skippedUntil": (st.get("skippedAt") + SKIP_TTL) if skipped else None,
        "release": rel if available else None,
        "checkedAt": _check_cache["at"] or None,
        "checkTtl": CHECK_TTL,
        "error": err,
        "job": job,
        "canInstall": None,
        "cannotInstall": None,
        "rollback": None,
        "lastResult": last_result(),
    }
    reason = None
    if available or os.path.isdir(_backup_path()):
        reason = _cannot_install_reason()
    if available:
        out["canInstall"] = reason is None
        out["cannotInstall"] = reason
    rb = rollback_info()
    # Offered only when rollback() would accept it: same checks, same answer.
    if rb and reason is None and not _rollback_problem(rb, app_bundle_path()):
        out["rollback"] = {"version": rb["version"], "direction": rb["direction"]}
    ju = st.get("justUpdated")
    if isinstance(ju, dict) and ju.get("version") == cur:
        out["justUpdated"] = ju
    return out


# ── signature checks ───────────────────────────────────────────────────────

def _designated_requirement(app):
    """The running app's designated requirement - the rule a replacement must
    satisfy to count as the same app signed by the same certificate."""
    try:
        r = subprocess.run(["codesign", "-d", "-r-", app],
                           capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        # Ad-hoc signatures print it as a comment ("# designated => cdhash ...").
        line = line.strip().lstrip("#").strip()
        if line.startswith("designated =>"):
            return line[len("designated =>"):].strip()
    return None


def verify_bundle(new_app, current_app, expect_version=None):
    """None if new_app may replace current_app, else the reason it may not."""
    if not os.path.isdir(new_app):
        return "the download has no Mattdaemon.app in it"
    try:
        with open(os.path.join(new_app, "Contents", "Info.plist"), "rb") as f:
            new_info = plistlib.load(f)
        with open(os.path.join(current_app, "Contents", "Info.plist"), "rb") as f:
            cur_info = plistlib.load(f)
    except Exception:
        return "the download's Info.plist cannot be read"
    if new_info.get("CFBundleIdentifier") != cur_info.get("CFBundleIdentifier"):
        return "the download is a different app"
    if expect_version and new_info.get("CFBundleShortVersionString") != expect_version:
        return "the download says it is %s, not %s" % (
            new_info.get("CFBundleShortVersionString"), expect_version)
    r = subprocess.run(["codesign", "--verify", "--deep", "--strict", new_app],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return "the download's signature is broken"
    req = _designated_requirement(current_app)
    if not req or "cdhash" in req:
        return "this copy has no certificate to check the download against"
    r = subprocess.run(["codesign", "--verify", "--deep", "--strict",
                        "-R=" + req, new_app], capture_output=True, text=True)
    if r.returncode != 0:
        return ("the download is not signed by the same certificate as this copy"
                " - a copy you built yourself updates with git pull and ./build.sh --install")
    return None


# ── applying ───────────────────────────────────────────────────────────────

SWAP_SCRIPT = r"""#!/bin/bash
# Mattdaemon update: quit the app, swap the bundle, start the new one.
# Written and started by updater.py; runs detached so it outlives the app.
#
# Rules this script keeps:
#  - one swap at a time: it holds a lock (a directory, made atomically, with
#    its pid inside); a second swap refuses while that pid is alive,
#  - leftovers of an earlier swap that was cut off are tidied here, under the
#    lock, and never ones that belong to a live process,
#  - the kept previous copy is moved aside, not deleted, until the new app is
#    in place, and comes back if anything fails,
#  - nothing that may hold the running app is ever deleted.
set -u
APP="$1"; NEW="$2"; BAK="$3"; PID="$4"; BID="$5"
KIND="${6:-update}"; TO="${7:-}"; FROM="${8:-}"; RESULT="${9:-}"
OPEN="${MATTDAEMON_OPEN_CMD:-open}"
BASE="$(dirname "$BAK")"
LOCK="$BASE/swap.lock"
# What happened, for the engine that starts next to show (updater.last_result).
result() {
    [ -n "$RESULT" ] || return 0
    printf '{"ok": %s, "kind": "%s", "version": "%s", "from": "%s", "message": "%s", "at": %s}\n' \
        "$1" "$KIND" "$TO" "$FROM" "$2" "$(date +%s)" > "$RESULT.tmp" && mv "$RESULT.tmp" "$RESULT"
}
echo "$(date '+%F %T') $KIND: $NEW -> $APP"

# ── the lock ──
# The lock holds the owner's pid and that process's start time. A pid on its
# own is not proof: after a reboot or a long while the same number can belong
# to some unrelated process, and the lock would then never be let go. So the
# holder counts only while the pid is alive AND started when the lock says it
# did, and never for longer than 15 minutes (a real swap takes seconds).
started() { LC_ALL=C ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' | sed 's/^ //; s/ $//'; }
if ! mkdir "$LOCK" 2>/dev/null; then
    HOLDER="$(sed -n 1p "$LOCK/pid" 2>/dev/null || true)"
    HELD_START="$(sed -n 2p "$LOCK/pid" 2>/dev/null || true)"
    OLD="$(find "$LOCK" -maxdepth 0 -mmin +15 2>/dev/null)"
    if [ -n "$HOLDER" ] && [ -z "$OLD" ] && kill -0 "$HOLDER" 2>/dev/null \
       && { [ -z "$HELD_START" ] || [ "$(started "$HOLDER")" = "$HELD_START" ]; }; then
        echo "$KIND: another swap (pid $HOLDER) is still running - nothing done"
        exit 3
    fi
    # Its owner is gone (or the pid is someone else's now, or it is too old):
    # a stale lock. Take it over, or give up if someone else took it in the
    # meantime.
    rm -rf "$LOCK"
    if ! mkdir "$LOCK" 2>/dev/null; then
        echo "$KIND: another swap took the lock - nothing done"
        exit 3
    fi
fi
printf '%s\n%s\n' "$$" "$(started $$)" > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT

# ── leftovers of a swap that was cut off (we hold the lock) ──
STAGE="$BASE/Mattdaemon-rollback.app"
if [ "$NEW" != "$STAGE" ] && [ -e "$STAGE" ]; then
    echo "$KIND: removing a leftover $STAGE"
    rm -rf "$STAGE"
fi
for LEFT in "$BAK".old-*; do
    [ -e "$LEFT" ] || continue
    OWNER="${LEFT##*.old-}"
    if kill -0 "$OWNER" 2>/dev/null; then continue; fi    # never one a live process may own
    if [ ! -e "$BAK" ]; then
        echo "$KIND: putting a kept copy left aside back ($LEFT)"
        mv "$LEFT" "$BAK"
    else
        echo "$KIND: removing a surplus kept copy ($LEFT)"
        rm -rf "$LEFT"
    fi
done

sleep 1    # let the page get its answer before the app goes
if [ -n "$BID" ]; then
    osascript -e "if application id \"$BID\" is running then tell application id \"$BID\" to quit" >/dev/null 2>&1 || true
fi
for _ in $(seq 1 60); do kill -0 "$PID" 2>/dev/null || break; sleep 0.5; done
if kill -0 "$PID" 2>/dev/null; then kill "$PID" 2>/dev/null; sleep 2; fi

# ── the swap ──
OLD="$BAK.old-$$"
if [ -e "$BAK" ] && ! mv "$BAK" "$OLD"; then
    echo "$KIND: could not move the kept copy aside - left as it was"
    result false "the kept previous copy could not be moved aside, so nothing was changed"
    $OPEN "$APP"; exit 1
fi
# Put the kept copy back - only into an empty place, never over anything.
restore_kept() { if [ -e "$OLD" ] && [ ! -e "$BAK" ]; then mv "$OLD" "$BAK"; fi; return 0; }
if ! mv "$APP" "$BAK"; then
    echo "$KIND: could not move the old app aside - left as it was"
    if [ ! -e "$BAK" ]; then restore_kept; fi
    result false "the running app could not be moved aside, so nothing was changed"
    $OPEN "$APP"; exit 1
fi
# From here the running app is at $BAK: that path is never deleted below.
if ditto --noextattr --noqtn "$NEW" "$APP" && codesign --verify --deep --strict "$APP"; then
    xattr -rd com.apple.FinderInfo "$APP" 2>/dev/null || true
    echo "$KIND: installed"
    rm -rf "$OLD"
    result true "installed"
    rm -rf "$NEW"
    $OPEN "$APP"
    exit 0
fi
echo "$KIND: install failed - putting the old app back"
FAILED="$APP.failed-$$"
if [ -e "$APP" ] && ! mv "$APP" "$FAILED"; then
    echo "$KIND: the broken new copy could not be moved away; the old app is kept at $BAK"
    result false "the new copy failed and could not be moved away; your previous app is kept at $BAK"
    $OPEN "$BAK"; exit 1
fi
if mv "$BAK" "$APP"; then
    restore_kept
    rm -rf "$FAILED"
    if [ "$KIND" = rollback ]; then rm -rf "$NEW"; fi
    result false "the new copy could not be put in place or failed its signature check, so the previous one was put back"
    $OPEN "$APP"
else
    # The old app is still whole at $BAK, and the kept copy at $OLD: leave both.
    echo "$KIND: could not put the old app back; it is kept at $BAK"
    result false "the new copy failed and the previous app could not be put back; it is kept at $BAK"
    $OPEN "$BAK"
fi
exit 1
"""


def _set_job(**kw):
    with _lock:
        _job.update(kw)


def apply_update(app_pid=None, wait=False):
    """Start downloading and installing the latest release.

    Returns at once (the page polls status for progress) unless `wait`, which
    the tests use. `app_pid` is the process to wait for before swapping -
    the native app, i.e. this server's parent.
    """
    with _lock:
        if _job["phase"] in BUSY:
            return {"ok": False, "error": "an update is already running"}
        rel = _check_cache["release"]
    if swap_running():
        return {"ok": False, "error": "an update is still being put in place"}
    if not rel or not is_newer(rel["version"], current_version()):
        return {"ok": False, "error": "no newer version to install"}
    reason = _cannot_install_reason()
    if reason:
        return {"ok": False, "error": reason}
    if not rel.get("sha256"):
        return {"ok": False, "error": "the release has no checksum to verify the download against"}
    _set_job(phase="downloading", progress=0, error=None, version=rel["version"])
    t = threading.Thread(target=_run_update, args=(rel, app_pid or _app_pid()),
                         daemon=True)
    t.start()
    if wait:
        t.join()
    return {"ok": True}


def _app_pid():
    """The process the swap waits for: the native app, i.e. our parent. Tests
    name a stand-in so the swap never waits for (or kills) a real process."""
    v = os.environ.get("MATTDAEMON_APP_PID") or ""
    try:
        if v.startswith("@"):            # tests: read it from a file, so it can change
            with open(v[1:]) as f:
                v = f.read().strip()
        return int(v or 0) or os.getppid()
    except (OSError, ValueError):
        return os.getppid()


def _write_swap_script(base):
    # A new file put in place, never the old one rewritten: bash reads a
    # script as it goes, so a swap still running keeps reading its own copy.
    script = os.path.join(base, "swap.sh")
    tmp = script + ".%d.tmp" % os.getpid()
    with open(tmp, "w") as f:
        f.write(SWAP_SCRIPT)
    os.chmod(tmp, 0o755)
    os.replace(tmp, script)
    return script


SWAP_LOCK_MAX_AGE = 15 * 60     # a real swap takes seconds; older is stale


def _proc_started(pid):
    """`ps -o lstart` for pid, whitespace-normalised like swap.sh's, or ''."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5, env=dict(os.environ, LC_ALL="C")).stdout
    except Exception:
        return ""
    return " ".join(out.split())


def swap_running():
    """The pid of a swap that holds the lock and is alive, else None.

    The same rule as swap.sh: the pid counts only while it is alive, started
    when the lock says it did (a reused pid is someone else), and the lock is
    under 15 minutes old.
    """
    lock = os.path.join(updates_dir(), "swap.lock")
    try:
        with open(os.path.join(lock, "pid")) as f:
            lines = f.read().split("\n")
        pid = int(lines[0].strip())
        held = " ".join(lines[1].split()) if len(lines) > 1 else ""
        if _now() - os.stat(lock).st_mtime > SWAP_LOCK_MAX_AGE:
            return None
        os.kill(pid, 0)
    except (OSError, ValueError):
        return None
    if held and _proc_started(pid) != held:
        return None
    return pid


def _bundle_id(app):
    if os.environ.get("MATTDAEMON_UPDATE_NO_QUIT"):
        return ""        # tests: never ask a real app to quit
    try:
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            return plistlib.load(f).get("CFBundleIdentifier", "")
    except Exception:
        return ""


def _start_swap(kind, app, new, backup, app_pid, to_version):
    base = updates_dir()
    script = _write_swap_script(base)
    try:
        os.remove(_result_path())
    except OSError:
        pass
    log = open(os.path.join(base, "update.log"), "a")
    p = subprocess.Popen(
        ["/bin/bash", script, app, new, backup, str(app_pid), _bundle_id(app),
         kind, to_version, current_version(), _result_path()],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        start_new_session=True, close_fds=True)
    log.close()

    # Normally this engine is gone long before the swap ends (the app quits and
    # takes it along). If it is still here when the swap ends - the swap gave
    # up before quitting anything, or a test - say how it went, so the page
    # shows the outcome instead of "installing" for ever.
    def _watch():
        p.wait()
        res = last_result() or {}
        if res.get("ok"):
            _set_job(phase="installed", progress=100)
        else:
            last = (_log_tail(1) or ["the swap failed"])[-1]
            last = re.sub(r"^\S+ \S+ ", "", last)       # drop a date stamp
            _set_job(phase="error", error=(res.get("message") or last)
                     + " - see update.log")
    threading.Thread(target=_watch, daemon=True).start()
    return p


def rollback(app_pid=None, wait=False):
    """Put the copy the last update replaced back, by the same swap as an
    update: it must pass the same signature checks, the running copy becomes
    the new backup (so you can go forward again), and a failure restores the
    running copy."""
    with _lock:
        if _job["phase"] in BUSY:
            return {"ok": False, "error": "an update is already running"}
    if swap_running():
        return {"ok": False, "error": "an update is still being put in place"}
    reason = _cannot_install_reason()
    if reason:
        return {"ok": False, "error": reason}
    rb = rollback_info()
    if not rb:
        return {"ok": False, "error": "there is no previous version kept to go back to"}
    app = app_bundle_path()
    _rb_verified.clear()                   # check the copy as it is right now
    why = _rollback_problem(rb, app)
    if why:
        return {"ok": False, "error": why}
    base = updates_dir()
    stage = os.path.join(base, "Mattdaemon-rollback.app")
    shutil.rmtree(stage, ignore_errors=True)
    r = subprocess.run(["ditto", rb["path"], stage], capture_output=True, text=True)
    if r.returncode != 0:
        return {"ok": False, "error": "the previous copy could not be staged"}
    st = _load_state()
    st["justUpdated"] = {"version": rb["version"], "from": current_version(),
                         "notes": "", "rollback": True,
                         "direction": rb["direction"]}
    # Going back means you did not want this version: do not offer it again
    # straight away. The normal 7-day skip, so it comes back after a week.
    if rb["direction"] == "back":
        st["skipped"] = current_version()
        st["skippedAt"] = _now()
    _save_state(st)
    _set_job(phase="installing", progress=100, error=None, version=rb["version"])
    p = _start_swap("rollback", app, stage, rb["path"], app_pid or _app_pid(), rb["version"])
    if wait:
        p.wait()
    return {"ok": True, "version": rb["version"]}


def _run_update(rel, app_pid):
    app = app_bundle_path()
    base = updates_dir()
    work = tempfile.mkdtemp(prefix="dl-", dir=base)
    try:
        # 1. download, hashing as it arrives
        zpath = os.path.join(work, ASSET_NAME)
        h = hashlib.sha256()
        got = 0
        with _open_download(rel) as r, open(zpath, "wb") as f:
            total = rel.get("size") or int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(64 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if total:
                    _set_job(progress=min(99, int(got * 100 / total)))
        _set_job(phase="verifying", progress=100)
        if h.hexdigest() != rel["sha256"]:
            raise RuntimeError("the download does not match GitHub's checksum")

        # 2. unpack and check who made it
        stage = os.path.join(work, "stage")
        os.makedirs(stage)
        r = subprocess.run(["ditto", "-x", "-k", zpath, stage],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("the download could not be unpacked")
        new_app = os.path.join(stage, "Mattdaemon.app")
        subprocess.run(["xattr", "-cr", new_app], capture_output=True)
        why = verify_bundle(new_app, app, expect_version=rel["version"])
        if why:
            raise RuntimeError(why)

        # 3. hand over to the swap script, which outlives us
        ready = os.path.join(base, "Mattdaemon-%s.app" % rel["version"])
        shutil.rmtree(ready, ignore_errors=True)
        subprocess.run(["ditto", new_app, ready], check=True, capture_output=True)
        backup = _backup_path()
        st = _load_state()
        st["justUpdated"] = {"version": rel["version"], "from": current_version(),
                             "notes": rel.get("notes", "")}
        st.pop("skipped", None)
        st.pop("skippedAt", None)
        _save_state(st)
        _set_job(phase="installing")
        _start_swap("update", app, ready, backup, app_pid, rel["version"])
    except Exception as e:
        _set_job(phase="error", error=str(e) or e.__class__.__name__)
    finally:
        shutil.rmtree(work, ignore_errors=True)
