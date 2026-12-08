import io
import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest

import cf_renew
from cf_renew import Clearance

NOW = datetime(2026, 12, 8, 4, 0, tzinfo=timezone.utc)
COOKIE = "c" * 80
FRESH = "f" * 80


@pytest.fixture
def cf_file(tmp_path, monkeypatch):
    path = tmp_path / "clearance.json"
    monkeypatch.setattr(cf_renew, "CF_FILE", str(path))
    monkeypatch.setattr(cf_renew.time, "sleep", lambda s: None)
    return path


def put(path, solved_at, cookie=COOKIE):
    cf_renew.save(str(path), Clearance(cookie, "ua/1", solved_at))


def fake(monkeypatch, valid=(), solved=None, fail=0):
    """works() accepts cookies in `valid`; solve() fails `fail` times, then
    returns `solved`. Returns the list of solve() calls."""
    calls = []

    def solve():
        calls.append(1)
        if len(calls) <= fail or solved is None:
            raise RuntimeError("challenge loop")
        return Clearance(solved, "ua/2", NOW)

    monkeypatch.setattr(cf_renew, "works", lambda c: c.cf_clearance in valid)
    monkeypatch.setattr(cf_renew, "solve", solve)
    return calls


def test_save_is_readable_by_others_and_roundtrips(cf_file):
    put(cf_file, NOW)
    assert stat.S_IMODE(os.stat(cf_file).st_mode) == 0o644
    assert cf_renew.load(str(cf_file)) == Clearance(COOKIE, "ua/1", NOW)
    assert not [p for p in os.listdir(cf_file.parent) if p.startswith(".clearance-")]


def test_valid_young_cookie_is_left_alone(cf_file, monkeypatch):
    put(cf_file, NOW - timedelta(days=2))
    calls = fake(monkeypatch, valid={COOKIE})
    ok, msg = cf_renew.renew_pass(False, NOW)
    assert ok and not calls and msg.startswith("valid, age 2d")


@pytest.mark.parametrize("age,valid", [(timedelta(days=6), {COOKIE, FRESH}), (timedelta(days=1), {FRESH})])
def test_old_or_rejected_cookie_is_renewed(cf_file, monkeypatch, age, valid):
    put(cf_file, NOW - age)
    calls = fake(monkeypatch, valid=valid, solved=FRESH)
    ok, msg = cf_renew.renew_pass(False, NOW)
    assert ok and len(calls) == 1 and msg.startswith("renewed")
    assert cf_renew.load(str(cf_file)).cf_clearance == FRESH


def test_missing_file_is_solved(cf_file, monkeypatch):
    fake(monkeypatch, valid={FRESH}, solved=FRESH)
    assert cf_renew.renew_pass(False, NOW)[0]
    assert cf_renew.load(str(cf_file)).user_agent == "ua/2"


def test_retries_then_gives_up_without_touching_the_file(cf_file, monkeypatch):
    put(cf_file, NOW - timedelta(days=9))
    calls = fake(monkeypatch, valid=set(), solved=None)
    ok, msg = cf_renew.renew_pass(False, NOW)
    assert not ok and len(calls) == cf_renew.SOLVE_ATTEMPTS
    assert cf_renew.load(str(cf_file)).cf_clearance == COOKIE
    assert "challenge loop" in msg


def test_solved_but_rejected_cookie_is_not_written(cf_file, monkeypatch):
    put(cf_file, NOW - timedelta(days=9))
    fake(monkeypatch, valid=set(), solved=FRESH)
    ok, msg = cf_renew.renew_pass(False, NOW)
    assert not ok and "rejected" in msg
    assert cf_renew.load(str(cf_file)).cf_clearance == COOKIE


def test_second_attempt_can_succeed(cf_file, monkeypatch):
    calls = fake(monkeypatch, valid={FRESH}, solved=FRESH, fail=1)
    assert cf_renew.renew_pass(False, NOW)[0] and len(calls) == 2


def test_cookie_never_appears_in_output(cf_file, monkeypatch, capsys):
    put(cf_file, NOW - timedelta(days=9))
    fake(monkeypatch, valid={FRESH}, solved=FRESH)
    ok, msg = cf_renew.renew_pass(False, NOW)
    out = capsys.readouterr().out + msg
    assert ok and COOKIE not in out and FRESH not in out and "80 chars" in out


def test_set_verifies_before_writing(cf_file, monkeypatch):
    fake(monkeypatch, valid={FRESH})
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{COOKIE}\nua/x\n"))
    assert cf_renew.cmd_set() == 1 and not cf_file.exists()
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{FRESH}\nua/x\n"))
    assert cf_renew.cmd_set() == 0
    assert json.loads(cf_file.read_text())["user_agent"] == "ua/x"


def test_reporter_sends_resolved_only_on_change(monkeypatch):
    sent = []

    class Resp:
        def close(self):
            pass

    def urlopen(req, timeout):
        sent.append(json.loads(req.data)["status"])
        return Resp()

    monkeypatch.setattr(cf_renew.urllib.request, "urlopen", urlopen)
    r = cf_renew.Reporter("http://opsbot")
    for firing in [False, False, True, True, False, False]:
        r.send(firing, "m")
    assert sent == ["resolved", "firing", "firing", "resolved"]
