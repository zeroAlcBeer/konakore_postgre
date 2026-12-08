"""Keep a valid konachan.com cf_clearance cookie for the worker.

konachan.com sits behind Cloudflare. The worker's range backfill replays a
browser-issued cf_clearance cookie together with the User-Agent it was issued
to. This service owns that pair: it writes {cf_clearance, user_agent,
solved_at} into one JSON file on a volume shared with the worker
(KONACHAN_CF_FILE there), replacing it atomically.

    python cf_renew.py           # loop: check every CHECK_INTERVAL, renew when needed
    python cf_renew.py --once    # one check/renew pass, exit non-zero on failure
    python cf_renew.py --force   # renew now even if the cookie is still valid
    python cf_renew.py set       # read cookie and UA (two lines) from stdin, verify, write

A pass renews when the file is missing, the cookie no longer works, or it is
older than MAX_AGE; after a failed pass the next one comes in RETRY_INTERVAL. Failures go to opsbot (ALERTCENTER_URL); the cookie value
is never logged.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

CHECK_URL = "https://konachan.com/post.json?limit=1"
SOURCE = "cf-renew"


def env_duration(name: str, default: timedelta) -> timedelta:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[raw[-1]]
    return timedelta(seconds=float(raw[:-1]) * unit)


CF_FILE = os.environ.get("CF_FILE", "/data/clearance.json")
CHECK_INTERVAL = env_duration("CHECK_INTERVAL", timedelta(days=1))
MAX_AGE = env_duration("MAX_AGE", timedelta(days=6))
RETRY_INTERVAL = env_duration("RETRY_INTERVAL", timedelta(hours=1))  # after a failed pass
ALERTCENTER_URL = os.environ.get("ALERTCENTER_URL", "")
SOLVE_ATTEMPTS = 3


def fmt(d: timedelta) -> str:
    h = d.total_seconds() / 3600
    return f"{h:g}h" if h < 48 else f"{h / 24:g}d"


def log(msg: str) -> None:
    print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {msg}", flush=True)


@dataclass
class Clearance:
    cf_clearance: str
    user_agent: str
    solved_at: datetime

    def to_json(self) -> str:
        return json.dumps(
            {
                "cf_clearance": self.cf_clearance,
                "user_agent": self.user_agent,
                "solved_at": self.solved_at.isoformat(timespec="seconds"),
            }
        )


def load(path: str) -> Clearance | None:
    try:
        with open(path) as f:
            d = json.load(f)
        return Clearance(d["cf_clearance"], d["user_agent"], datetime.fromisoformat(d["solved_at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save(path: str, c: Clearance) -> None:
    """Replace the file atomically: the worker must never read half a file."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".clearance-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(c.to_json())
        os.chmod(tmp, 0o644)  # the worker runs as another user
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def works(c: Clearance) -> bool:
    """True when konachan.com answers JSON with this cookie and UA.

    curl, not urllib: Cloudflare also looks at the TLS fingerprint, and curl
    is what has been verified to pass with a browser-issued cookie.
    """
    try:
        out = subprocess.run(
            ["curl", "-s", "-m", "30", "-A", c.user_agent,
             "--cookie", f"cf_clearance={c.cf_clearance}", CHECK_URL],
            capture_output=True, text=True, timeout=45, check=False,
        ).stdout
    except subprocess.TimeoutExpired:
        return False
    return out.lstrip().startswith("[")


def solve() -> Clearance:
    """Pass the Cloudflare challenge in headless Camoufox and read the cookie."""
    from camoufox.sync_api import Camoufox  # heavy; only needed here

    # geoip: timezone and locale follow the egress IP. With the container's
    # UTC against an IP elsewhere, Cloudflare still hands out a cookie but
    # konachan.com rejects it (403); the matching timezone makes it pass.
    # i_know_what_im_doing: silences the LeakWarning about canvas noise, which
    # comes with the spoofed identity on purpose.
    with Camoufox(headless=True, geoip=True, i_know_what_im_doing=True) as browser:
        page = browser.new_page()
        try:
            page.goto(CHECK_URL, timeout=60000)
        except Exception:
            pass  # the challenge page may abort navigation; the cookie can still land
        ua = page.evaluate("navigator.userAgent")
        for _ in range(90):  # 90 x 2s = 3 min
            page.wait_for_timeout(2000)
            try:
                cookies = page.context.cookies("https://konachan.com")
            except Exception:
                continue
            cf = next((x["value"] for x in cookies if x["name"] == "cf_clearance"), None)
            if cf:
                return Clearance(cf, ua, datetime.now(timezone.utc))
    raise RuntimeError("no cf_clearance after the 3 min polling budget")


class Reporter:
    """Posts renew_failed to opsbot: firing on every failure, resolved on the
    first pass of the process and when a failure clears."""

    def __init__(self, url: str):
        self.url = url
        self.last: bool | None = None

    def send(self, firing: bool, msg: str) -> None:
        if not self.url or (self.last is False and not firing):
            return
        self.last = firing
        body = json.dumps({
            "source": SOURCE,
            "event_id": "renew_failed",
            "severity": "error",
            "fingerprint": f"{SOURCE}:renew_failed",
            "status": "firing" if firing else "resolved",
            "message": msg if firing else "ok",
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }).encode()
        req = urllib.request.Request(
            self.url.rstrip("/") + "/api/v1/events", data=body,
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(req, timeout=10).close()
        except OSError as e:
            log(f"report failed: {e}")


def describe(c: Clearance) -> str:
    return f"cookie {len(c.cf_clearance)} chars, solved {c.solved_at:%Y-%m-%d %H:%M}Z, UA {c.user_agent}"


def renew_pass(force: bool, now: datetime | None = None) -> tuple[bool, str]:
    """One check/renew pass. Returns (ok, message)."""
    now = now or datetime.now(timezone.utc)
    cur = load(CF_FILE)
    if cur and not force:
        age = now - cur.solved_at
        if age < MAX_AGE and works(cur):
            return True, f"valid, age {age.days}d ({describe(cur)})"
        reason = "expired by age" if age >= MAX_AGE else "rejected by konachan.com"
        log(f"renewing: current {reason}")
    else:
        log("renewing: " + ("forced" if cur else f"no valid {CF_FILE}"))

    errors = []
    for attempt in range(1, SOLVE_ATTEMPTS + 1):
        try:
            new = solve()
        except Exception as e:  # browser crashes, timeouts, challenge loops
            errors.append(f"attempt {attempt}: {type(e).__name__}: {e}"[:200])
            log(f"solve attempt {attempt} failed: {errors[-1]}")
            time.sleep(5)
            continue
        if len(new.cf_clearance) < 50:
            errors.append(f"attempt {attempt}: cookie too short ({len(new.cf_clearance)} chars)")
        elif not works(new):
            errors.append(f"attempt {attempt}: solved cookie rejected by konachan.com")
        else:
            save(CF_FILE, new)
            return True, f"renewed ({describe(new)})"
        log(errors[-1])
    return False, "renew failed, file untouched: " + "; ".join(errors)


def cmd_set() -> int:
    """Manual fallback when the solver cannot pass (interactive captcha)."""
    lines = sys.stdin.read().splitlines()
    if len(lines) < 2:
        print("stdin: line 1 cf_clearance, line 2 User-Agent", file=sys.stderr)
        return 2
    c = Clearance(lines[0].strip(), lines[1].strip(), datetime.now(timezone.utc))
    if not works(c):
        print("konachan.com rejected this cookie/UA pair; file untouched", file=sys.stderr)
        return 1
    save(CF_FILE, c)
    log(f"set manually ({describe(c)})")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("command", nargs="?", choices=["set"])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    if args.command == "set":
        return cmd_set()

    reporter = Reporter(ALERTCENTER_URL)
    log(f"cf-renew: file {CF_FILE}, check every {fmt(CHECK_INTERVAL)}, max age {fmt(MAX_AGE)}, retry {fmt(RETRY_INTERVAL)}")
    force = args.force
    while True:
        ok, msg = renew_pass(force)
        force = False
        log(msg)
        reporter.send(not ok, msg)
        if args.once or args.force:
            return 0 if ok else 1
        time.sleep((CHECK_INTERVAL if ok else RETRY_INTERVAL).total_seconds())


if __name__ == "__main__":
    sys.exit(main())
