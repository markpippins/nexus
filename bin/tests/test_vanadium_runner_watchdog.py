"""Hermetic tests for bin/vanadium_runner_watchdog.py.

The watchdog's whole value is that it stays quiet while the runner is healthy
and says something once when it is not, so these tests pin the transition
logic, the state file, the "probe failure is not an outage" rule, and — since
2026-11-26 — the LAN-path probe, which is the half that would have caught the
outage where the runner stayed online and its address went dead.

    python3 -m pytest bin/tests/test_vanadium_runner_watchdog.py -q
"""
from __future__ import annotations

import contextlib
import json
import socket
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import vanadium_runner_watchdog as wd  # noqa: E402

ONLINE_ROW = {"name": "vanadium", "status": "online", "busy": False}
OFFLINE_ROW = {"name": "vanadium", "status": "offline", "busy": False}
TITANIUM_ROW = {"name": "titanium", "status": "online", "busy": False}


# ── classification ────────────────────────────────────────────────────────

def test_online_only_when_the_runner_says_online():
    assert wd.classify([TITANIUM_ROW, ONLINE_ROW]) == wd.ONLINE
    assert wd.classify([TITANIUM_ROW, OFFLINE_ROW]) == wd.OFFLINE


def test_a_missing_runner_is_alarmed_not_ignored():
    assert wd.classify([TITANIUM_ROW]) == wd.MISSING
    assert wd.classify([]) == wd.MISSING
    assert "not present" in wd._down_message(wd.MISSING)


# ── transitions ───────────────────────────────────────────────────────────

def test_first_healthy_observation_is_silent():
    d = wd.decide(None, wd.ONLINE, now=1_000)
    assert d.alert is None and d.message == ""


def test_first_observation_while_down_alerts_once():
    d = wd.decide(None, wd.OFFLINE, now=1_000)
    assert d.alert == wd.ALERT_DOWN
    assert "OFFLINE" in d.message
    assert "runbook-vanadium-ci-runner-recovery" in d.message
    assert "Do not relabel" in d.message


def test_repeated_offline_observations_do_not_repeat_the_alert():
    prev = {"status": wd.OFFLINE, "since": 1_000}
    for now in (1_120, 1_240, 100_000):
        assert wd.decide(prev, wd.OFFLINE, now=now).alert is None


def test_online_to_offline_alerts_with_uptime_context():
    prev = {"status": wd.ONLINE, "since": 1_000}
    d = wd.decide(prev, wd.OFFLINE, now=1_000 + 3 * 3600 + 600)
    assert d.alert == wd.ALERT_DOWN
    assert "3h10m" in d.message


def test_recovery_alerts_with_downtime():
    prev = {"status": wd.OFFLINE, "since": 1_000}
    d = wd.decide(prev, wd.ONLINE, now=1_000 + 95 * 60 + 30)
    assert d.alert == wd.ALERT_RECOVERED
    assert "back online after 1h35m" in d.message
    assert "rerun" in d.message


def test_offline_to_missing_is_also_an_alert():
    prev = {"status": wd.OFFLINE, "since": 1_000}
    assert wd.decide(prev, wd.MISSING, now=1_100).alert == wd.ALERT_DOWN


# ── LAN probe ─────────────────────────────────────────────────────────────

def test_probe_lan_is_up_when_a_listener_answers():
    srv = socket.socket()
    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        assert wd.probe_lan("127.0.0.1", port, timeout=2) == wd.LAN_UP
    finally:
        srv.close()


def test_probe_lan_is_down_when_nothing_answers():
    # bind then release the port: the connect is refused, not accepted
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.close()
    assert wd.probe_lan("127.0.0.1", port, timeout=1) == wd.LAN_DOWN


def test_probe_lan_calls_a_name_that_does_not_resolve_down():
    assert wd.probe_lan("vanadium.invalid", 22, timeout=2) == wd.LAN_DOWN


def test_lan_break_while_the_runner_stays_online_pages():
    prev = {"status": wd.ONLINE, "since": 1_000, "checked_at": 1_500, "lan": wd.LAN_UP}
    d = wd.decide(prev, wd.ONLINE, now=1_620, lan=wd.LAN_DOWN)
    assert d.alert == wd.ALERT_LAN_DOWN
    assert d.lan == wd.LAN_DOWN
    assert "DEAD on the LAN" in d.message
    # The alert must point at the workflow that actually ships, not at a throwaway.
    assert ".github/workflows/vanadium-diagnostic.yml" in d.message
    assert "throwaway" not in d.message
    # ... and it must name a route the workstation token can take: dispatch an existing
    # workflow (Actions: write), never push or create a workflow file (Workflows scope).
    assert "gh workflow run vanadium-diagnostic.yml" in d.message
    assert "from the default branch" not in d.message
    assert "pg-backup-to-vanadium" in d.message
    assert "2m" in d.message          # last good check 120 s before this one


def test_a_dead_lan_is_not_reported_twice():
    prev = {"status": wd.ONLINE, "since": 1_000, "checked_at": 1_500,
            "lan": wd.LAN_DOWN, "lan_since": 1_560}
    for now in (1_620, 1_740, 99_999):
        d = wd.decide(prev, wd.ONLINE, now=now, lan=wd.LAN_DOWN)
        assert d.alert is None and d.message == ""


def test_a_healthy_pair_stays_silent():
    prev = {"status": wd.ONLINE, "since": 1_000, "len": wd.LAN_UP,
            "checked_at": 1_500, "lan": wd.LAN_UP}
    assert wd.decide(prev, wd.ONLINE, now=1_620, lan=wd.LAN_UP).alert is None


def test_lan_recovery_alerts_once():
    prev = {"status": wd.ONLINE, "since": 1_000, "lan": wd.LAN_DOWN, "lan_since": 1_600}
    d = wd.decide(prev, wd.ONLINE, now=1_600 + 90 * 60, lan=wd.LAN_UP)
    assert d.alert == wd.ALERT_LAN_RECOVERED
    assert "answers again on" in d.message and "1h30m" in d.message
    assert WIRED in d.message and WIFI in d.message
    assert "rerun" in d.message


def test_a_missing_lan_verdict_is_not_a_fault():
    prev = {"status": wd.ONLINE, "since": 1_000, "lan": wd.LAN_UP, "checked_at": 1_500}
    d = wd.decide(prev, wd.ONLINE, now=1_620, lan=None)
    assert d.alert is None and d.ok


def test_a_fully_dead_host_is_one_page_not_two():
    prev = {"status": wd.ONLINE, "since": 1_000, "checked_at": 1_500, "lan": wd.LAN_UP}
    d = wd.decide(prev, wd.OFFLINE, now=1_620, lan=wd.LAN_DOWN)
    assert d.alert == wd.ALERT_DOWN
    assert "OFFLINE" in d.message
    assert "DEAD on the LAN" not in d.message


def test_a_return_without_its_lan_identity_escalates():
    prev = {"status": wd.OFFLINE, "since": 1_620, "checked_at": 7_000,
            "lan": wd.LAN_DOWN, "lan_since": 1_620}
    d = wd.decide(prev, wd.ONLINE, now=7_400, lan=wd.LAN_DOWN)
    assert d.alert == wd.ALERT_LAN_DOWN
    assert "back online after" in d.message
    assert "without its LAN identity" in d.message
    assert "recorded down at" in d.message


def test_a_return_with_its_lan_identity_is_the_plain_recovery():
    prev = {"status": wd.OFFLINE, "since": 1_000, "lan": wd.LAN_DOWN, "lan_since": 1_000}
    d = wd.decide(prev, wd.ONLINE, now=1_000 + 3_600, lan=wd.LAN_UP)
    assert d.alert == wd.ALERT_RECOVERED
    assert "answers too" in d.message


def test_first_observation_with_a_dead_lan_pages():
    d = wd.decide(None, wd.ONLINE, now=1_000, lan=wd.LAN_DOWN)
    assert d.alert == wd.ALERT_LAN_DOWN
    assert "first check that probed them" in d.message


# ── state file ────────────────────────────────────────────────────────────

def test_state_round_trips(tmp_path):
    p = tmp_path / "state.json"
    assert wd.load_state(str(p)) is None
    wd.save_state(str(p), {"status": wd.OFFLINE, "since": 7})
    assert wd.load_state(str(p)) == {"status": wd.OFFLINE, "since": 7}


def test_corrupt_state_is_treated_as_first_run(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("not json")
    assert wd.load_state(str(p)) is None


# ── end-to-end check() with an injected probe ─────────────────────────────

def test_check_alerts_once_then_goes_quiet(tmp_path):
    p = tmp_path / "state.json"

    def probe(_repo):
        return [TITANIUM_ROW, OFFLINE_ROW]

    d1, ch1 = wd.check(state_path=str(p), fetch=probe, now=1_000,
                       alert_cmd=f"cat > {tmp_path}/alert.txt")
    d2, ch2 = wd.check(state_path=str(p), fetch=probe, now=1_060,
                       alert_cmd=f"cat > {tmp_path}/alert.txt")
    assert d1.alert == wd.ALERT_DOWN and ch1 == "alert-cmd"
    assert d2.alert is None and ch2 == ""
    assert "OFFLINE" in (tmp_path / "alert.txt").read_text()
    saved = json.loads(p.read_text())
    assert saved["status"] == wd.OFFLINE and saved["since"] == 1_000

    def healthy(_repo):
        return [TITANIUM_ROW, ONLINE_ROW]

    d3, _ = wd.check(state_path=str(p), fetch=healthy, now=1_060 + 300,
                     alert_cmd="true")
    assert d3.alert == wd.ALERT_RECOVERED
    assert json.loads(p.read_text())["since"] == 1_060 + 300


def test_check_records_the_lan_verdict_and_times_the_fault(tmp_path):
    p = tmp_path / "state.json"
    healthy = lambda _r: [ONLINE_ROW]                 # noqa: E731
    up = lambda: wd.LAN_UP                            # noqa: E731
    down = lambda: wd.LAN_DOWN                        # noqa: E731

    wd.check(state_path=str(p), fetch=healthy, now=1_000, lan_probe=up, alert_cmd="true")
    saved = json.loads(p.read_text())
    assert saved["lan"] == wd.LAN_UP and saved["lan_since"] == 1_000

    d, ch = wd.check(state_path=str(p), fetch=healthy, now=1_620, lan_probe=down,
                     alert_cmd=f"cat > {tmp_path}/lan.txt")
    assert d.alert == wd.ALERT_LAN_DOWN and ch == "alert-cmd"
    assert "DEAD on the LAN" in (tmp_path / "lan.txt").read_text()
    saved = json.loads(p.read_text())
    assert saved["lan"] == wd.LAN_DOWN and saved["lan_since"] == 1_620
    assert saved["since"] == 1_000          # the runner never dropped

    d2, _ = wd.check(state_path=str(p), fetch=healthy, now=1_740, lan_probe=down,
                     alert_cmd="true")
    assert d2.alert is None


def test_a_skipped_lan_probe_keeps_the_recorded_verdict(tmp_path):
    p = tmp_path / "state.json"
    wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=1_000,
             lan_probe=lambda: wd.LAN_DOWN, alert_cmd="true")
    wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=1_060, alert_cmd="true")
    saved = json.loads(p.read_text())
    assert saved["lan"] == wd.LAN_DOWN and saved["lan_since"] == 1_000


def test_dry_run_neither_writes_state_nor_alerts(tmp_path, capsys):
    p = tmp_path / "state.json"
    d, ch = wd.check(state_path=str(p), fetch=lambda _r: [OFFLINE_ROW], now=1_000, dry_run=True)
    assert d.alert == wd.ALERT_DOWN and ch == "dry-run"
    assert not p.exists()
    assert "[dry-run]" in capsys.readouterr().out


# ── CLI ───────────────────────────────────────────────────────────────────

def test_cli_exit_codes(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    up = lambda: wd.LAN_UP                # noqa: E731
    ok = lambda _r: [ONLINE_ROW]          # noqa: E731
    bad = lambda _r: [OFFLINE_ROW]        # noqa: E731
    assert wd.main(["--check", "--state", state, "--dry-run"], fetch=ok, lan_probe=up) == 0
    assert wd.main(["--check", "--state", state, "--dry-run"], fetch=bad, lan_probe=up) == 1
    assert wd.main(["--check", "--state", state, "--dry-run", "--json"],
                   fetch=bad, lan_probe=up) == 1
    assert wd.main(["--check", "--state", state, "--alert-cmd", "true"],
                   fetch=lambda _r: (_ for _ in ()).throw(RuntimeError("api down"))) == 2
    out = capsys.readouterr().out
    assert '"alert": "down"' in out or '"alert": "down"' in out


def test_cli_fails_when_only_the_lan_is_dead(tmp_path):
    state = str(tmp_path / "s.json")
    rc = wd.main(["--check", "--state", state, "--dry-run"],
                 fetch=lambda _r: [ONLINE_ROW], lan_probe=lambda: wd.LAN_DOWN)
    assert rc == 1


def test_cli_lan_pins_are_reported_in_json(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    wd.main(["--check", "--state", state, "--dry-run", "--json",
             "--lan-host", "10.0.0.9", "--lan-port", "2222"],
            fetch=lambda _r: [ONLINE_ROW], lan_probe=lambda: wd.LAN_DOWN)
    assert '"lan": "down"' in capsys.readouterr().out


def test_cli_no_lan_probe_restores_runner_only_behaviour(tmp_path):
    state = str(tmp_path / "s.json")
    rc = wd.main(["--check", "--state", state, "--dry-run", "--no-lan-probe"],
                 fetch=lambda _r: [ONLINE_ROW], lan_probe=lambda: wd.LAN_DOWN)
    assert rc == 0


def _boom(_repo):
    raise RuntimeError("gh: Resource not accessible by personal access token (HTTP 403)")


def test_probe_failure_does_not_look_like_an_outage(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    assert wd.main(["--check", "--state", state, "--alert-cmd", "true"], fetch=_boom) == 2
    saved = json.loads(Path(state).read_text())   # bookkeeping only, no runner claim
    assert saved["probe_failures"] == 1
    assert saved.get("status") is None
    assert saved.get("last_alert") is None
    assert "cannot read the runners API" in capsys.readouterr().err


# ── alert titles ──────────────────────────────────────────────────────────
# The forum fallback is the hands-free channel, and its thread title used to be
# one hardcoded "runner offline" for all four verdicts. That mislabels the
# case this probe was built for — an online runner with a dead LAN address —
# so the title follows the verdict.

def test_every_verdict_gets_its_own_title():
    assert wd._alert_title(wd.ALERT_DOWN) == wd.DEFAULT_ALERT_TITLE
    titles = {a: wd._alert_title(a) for a in
              (wd.ALERT_DOWN, wd.ALERT_RECOVERED, wd.ALERT_LAN_DOWN,
               wd.ALERT_LAN_RECOVERED)}
    assert len(set(titles.values())) == 4, titles


def test_lan_down_title_never_claims_the_runner_is_offline():
    title = wd._alert_title(wd.ALERT_LAN_DOWN)
    assert "LAN" in title
    assert "online" in title
    assert "offline" not in title.lower()


def test_an_unknown_verdict_falls_back_to_the_offline_title():
    assert wd._alert_title(None) == wd.DEFAULT_ALERT_TITLE
    assert wd._alert_title("something-new") == wd.DEFAULT_ALERT_TITLE


def test_the_forum_post_carries_the_verdict_title(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return None

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    channel = wd.notify("vanadium is heartbeating to GitHub but DEAD on the LAN.",
                        forum=True, title=wd._alert_title(wd.ALERT_LAN_DOWN))
    assert channel == "assembly"
    argv = seen["argv"]
    title = argv[argv.index("--title") + 1]
    assert title == wd.ALERT_TITLES[wd.ALERT_LAN_DOWN]
    assert "offline" not in title.lower()


# ── the forum is opt-in: a tick with no channel cannot post ────────────────
# 2026-11-27T23:44:33Z: a run that existed only to check the probe named no
# channel, inherited the forum fallback, and posted a real-looking outage to
# issues-and-open-questions. The fallback is now opt-in, and a tick with no
# channel at all refuses instead of posting — loudly, and without consuming the
# transition it could not deliver.

def test_notify_refuses_to_post_without_a_channel(monkeypatch):
    calls = []
    monkeypatch.setattr(wd.subprocess, "run", lambda *a, **k: calls.append(a))
    with pytest.raises(RuntimeError) as exc:
        wd.notify("The `vanadium` CI runner is OFFLINE.")
    assert "no delivery channel" in str(exc.value)
    assert "--alert-cmd" in str(exc.value)
    assert calls == [], "an unconfigured tick must not run the forum poster"


def test_the_forum_needs_an_explicit_opt_in(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv

    monkeypatch.setattr(wd.subprocess, "run", fake_run)
    assert wd.notify("outage", forum=True) == "assembly"
    assert "issues-and-open-questions" in seen["argv"]


def test_a_tick_with_no_channel_cannot_post_an_outage(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(wd.subprocess, "run", lambda *a, **k: calls.append(a))
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"status": wd.ONLINE, "since": 900,
                             "lan": wd.LAN_UP, "lan_since": 900}))
    before = p.read_text()

    d, ch = wd.check(state_path=str(p), fetch=lambda _r: [OFFLINE_ROW], now=1_000)
    assert d.alert == wd.ALERT_DOWN
    assert d.delivery_error and "no delivery channel" in d.delivery_error
    assert ch == "" and calls == [], "nothing may reach the forum"
    assert p.read_text() == before, "an undelivered transition must not advance the state"


def test_cli_refuses_a_live_tick_with_no_channel(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(wd.subprocess, "run", lambda *a, **k: calls.append(a))
    for var in ("NEXUS_ALERT_CMD", "NEXUS_ALERT_WEBHOOK", "NEXUS_ALERT_FORUM"):
        monkeypatch.delenv(var, raising=False)
    state = tmp_path / "s.json"

    with pytest.raises(SystemExit) as exc:
        wd.main(["--check", "--state", str(state)], fetch=lambda _r: [OFFLINE_ROW])
    assert exc.value.code == 2
    assert "--alert-cmd" in capsys.readouterr().err
    assert calls == []
    assert not state.exists(), "a refused tick must not write state either"


# ── maintenance windows ───────────────────────────────────────────────────
#
# A scheduled reboot takes the runner down for a minute or two. Without a quiet
# window the two-minute timer sees the drop and the return and pages twice; with
# one it stays silent, but a real outage that happens to start inside the window
# must still be reported once the window closes.

def _at_local(monkeypatch, hour, minute):
    """Freeze what the watchdog reads as local time, TZ-independently."""
    stamp = time.struct_time((2026, 1, 1, hour, minute, 0, 3, 1, 0))
    monkeypatch.setattr(wd.time, "localtime", lambda _ts: stamp)


def _window_around(ts, before=10, after=10):
    """A window spec that covers ts's local minute, +/- the given minutes."""
    m = wd.time.localtime(ts).tm_hour * 60 + wd.time.localtime(ts).tm_min
    start, end = (m - before) % 1440, (m + after) % 1440
    return wd.parse_window_spec(f"{wd._fmt_minute(start)}-{wd._fmt_minute(end)}")


def test_parse_window_spec_empty_means_no_window():
    assert wd.parse_window_spec(None) == ()
    assert wd.parse_window_spec("") == ()
    assert wd.parse_window_spec("   ") == ()


def test_parse_window_spec_reads_one_or_more_windows():
    assert wd.parse_window_spec("02:20-02:50") == ((140, 170),)
    assert wd.parse_window_spec("02:20-02:50, 03:10-03:20") == ((140, 170), (190, 200))
    assert wd.parse_window_spec("02:20-02:50;03:10-03:20") == ((140, 170), (190, 200))


def test_parse_window_spec_rejects_malformed_specs():
    """A typo must not silently disable the quiet window."""
    for bad in ("02:20", "2:2:0", "25:00-26:00", "02:70-03:00", "two-twenty", "02:20-"):
        with pytest.raises(ValueError):
            wd.parse_window_spec(bad)


def test_active_window_reports_the_window_it_matched(monkeypatch):
    _at_local(monkeypatch, 2, 35)
    assert wd.active_window(wd.parse_window_spec("02:20-02:50"), 0) == "02:20-02:50"
    assert wd.active_window(wd.parse_window_spec("02:20-02:50,03:00-04:00"), 0) == "02:20-02:50"
    # the end is exclusive, and a zero-length window matches nothing
    assert wd.active_window(wd.parse_window_spec("02:20-02:35"), 0) is None
    assert wd.active_window(wd.parse_window_spec("02:35-02:35"), 0) is None
    assert wd.active_window(wd.parse_window_spec("02:36-02:50"), 0) is None


def test_active_window_supports_a_window_crossing_midnight(monkeypatch):
    spec = wd.parse_window_spec("23:00-01:00")
    for hour, minute, inside in (
        (23, 0, True), (23, 59, True), (0, 30, True),
        (1, 0, False), (22, 59, False), (1, 1, False),
    ):
        _at_local(monkeypatch, hour, minute)
        assert bool(wd.active_window(spec, 1_700_000_000)) is inside, (hour, minute)


def test_no_window_means_the_old_behaviour(monkeypatch):
    _at_local(monkeypatch, 2, 35)
    assert wd.active_window((), 1_700_000_000) is None


def test_a_drop_inside_the_window_is_held_then_sent_when_it_closes(tmp_path):
    p = tmp_path / "state.json"
    alerts = tmp_path / "alerts.txt"
    cmd = f"cat >> {alerts}"
    down = lambda _r: [OFFLINE_ROW]        # noqa: E731

    # tick 1: healthy, before the window
    d0, _ = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=1_000,
                     alert_cmd=cmd)
    assert d0.alert is None

    # tick 2: goes down inside the window -> held, nothing delivered
    window = _window_around(1_060)
    d1, ch1 = wd.check(state_path=str(p), fetch=down, now=1_060,
                       maintenance=window, alert_cmd=cmd)
    assert d1.alert is None and ch1 == ""
    assert "holding the down alert" in d1.message
    assert not alerts.exists(), "a held alert must not be delivered"
    saved = json.loads(p.read_text())
    assert saved["status"] == wd.OFFLINE
    assert saved["pending_alert"] == wd.ALERT_DOWN

    # tick 3: window closed, still down -> exactly one alert, saying it was held
    d2, ch2 = wd.check(state_path=str(p), fetch=down, now=1_060 + 3_600,
                       maintenance=window, alert_cmd=cmd)
    assert d2.alert == wd.ALERT_DOWN and ch2 == "alert-cmd"
    assert "held during the maintenance window" in d2.message
    assert "still down" in d2.message
    assert "OFFLINE" in alerts.read_text()

    # tick 4: quiet again, and nothing owed any more
    d3, _ = wd.check(state_path=str(p), fetch=down, now=1_060 + 3_660,
                     maintenance=window, alert_cmd=cmd)
    assert d3.alert is None
    assert "pending_alert" not in json.loads(p.read_text())
    assert alerts.read_text().count("OFFLINE") == 1


def test_repeated_in_window_samples_keep_the_owed_alert(tmp_path):
    """Regression: the second in-window tick saw no new transition and dropped it.

    The two-minute timer fires many times inside a window. Only the first of
    those ticks sees a transition; the rest must carry the held alert forward,
    or the debt is forgotten and the deferred send at window close never fires.
    """
    p = tmp_path / "state.json"
    alerts = tmp_path / "alerts.txt"
    cmd = f"cat >> {alerts}"
    down = lambda _r: [OFFLINE_ROW]        # noqa: E731

    wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=1_000, alert_cmd=cmd)

    window = _window_around(1_060, 30, 30)     # wide enough for several samples
    for sample, now in enumerate((1_060, 1_120, 1_180, 1_240, 1_300), start=1):
        d, ch = wd.check(state_path=str(p), fetch=down, now=now,
                         maintenance=window, alert_cmd=cmd)
        assert d.alert is None and ch == "", f"sample {sample} delivered early"
        assert "holding the down alert" in d.message, f"sample {sample}: {d.message!r}"
        saved = json.loads(p.read_text())
        assert saved["pending_alert"] == wd.ALERT_DOWN, f"sample {sample} forgot the debt"
        assert not alerts.exists(), f"sample {sample} delivered while in the window"

    # Window closes with the runner still down: one deferred delivery, once.
    d, ch = wd.check(state_path=str(p), fetch=down, now=1_300 + 3_600,
                     maintenance=window, alert_cmd=cmd)
    assert d.alert == wd.ALERT_DOWN and ch == "alert-cmd"
    assert "held during the maintenance window" in d.message
    assert alerts.read_text().count("OFFLINE") == 1
    assert "pending_alert" not in json.loads(p.read_text())


def test_a_recovery_inside_the_window_is_dropped_not_queued(tmp_path):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"status": wd.OFFLINE, "since": 1_000}))
    d, ch = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=2_000,
                     maintenance=_window_around(2_000), alert_cmd="false")
    assert d.alert is None and ch == ""
    assert "holding the recovered alert" in d.message
    saved = json.loads(p.read_text())
    assert saved["status"] == wd.ONLINE
    assert "pending_alert" not in saved


def test_a_recovery_outside_the_window_still_alerts(tmp_path):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"status": wd.OFFLINE, "since": 1_000}))
    d, _ = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=2_000,
                    maintenance=_window_around(2_000 + 3_600), alert_cmd="true")
    assert d.alert == wd.ALERT_RECOVERED


def test_dry_run_inside_a_window_still_writes_nothing(tmp_path, capsys):
    p = tmp_path / "state.json"
    d, ch = wd.check(state_path=str(p), fetch=lambda _r: [OFFLINE_ROW], now=1_000,
                     dry_run=True, maintenance=_window_around(1_000))
    assert d.alert is None and ch == ""
    assert "holding the down alert" in d.message
    assert not p.exists()


def test_cli_window_holds_the_alert(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    now = int(time.time())
    label = wd.active_window(_window_around(now), now)
    code = wd.main(["--check", "--state", state, "--dry-run",
                    "--maintenance-window", label], fetch=lambda _r: [OFFLINE_ROW])
    # the exit code still reports the runner's status; only delivery is held
    assert code == 1
    assert "holding the down alert" in capsys.readouterr().out


def test_cli_rejects_a_malformed_window(tmp_path):
    state = str(tmp_path / "s.json")
    with pytest.raises(SystemExit) as exc:
        wd.main(["--check", "--state", state, "--dry-run", "--maintenance-window", "02:20"],
                fetch=lambda _r: [ONLINE_ROW])
    assert exc.value.code == 2
    assert not Path(state).exists()


# ── watchdog health: a blind probe must not be a silent probe ─────────────

def test_one_probe_failure_is_counted_but_silent(tmp_path):
    """A single failed probe is noise: it must not page and must not claim anything."""
    p = tmp_path / "s.json"
    d, ch = wd.check(state_path=str(p), fetch=_boom, now=1_000, alert_cmd="false")
    assert d.status == wd.PROBE_ERROR and d.alert is None and ch == ""
    saved = json.loads(p.read_text())
    assert saved["probe_failures"] == 1
    assert "status" not in saved
    assert saved.get("last_alert") != wd.ALERT_DOWN


def test_probe_failures_alert_once_at_the_threshold(tmp_path):
    """Three consecutive failures page once; the fourth does not page again."""
    p = tmp_path / "s.json"
    log = tmp_path / "alerts.txt"
    seen = []
    for now in (1_000, 1_120, 1_240, 1_360):
        d, _ = wd.check(state_path=str(p), fetch=_boom, now=now, alert_cmd=f"cat >> {log}")
        seen.append(d.alert)
    assert seen == [None, None, wd.ALERT_PROBE, None]
    text = log.read_text()
    assert text.count("BLIND") == 1
    assert "Administration: Read-only" in text
    assert "actions/runners" in text
    assert json.loads(p.read_text())["probe_failures"] == 4


def test_probe_recovery_is_announced_and_resets_the_counter(tmp_path):
    p = tmp_path / "s.json"
    log = tmp_path / "alerts.txt"
    for now in (1_000, 1_120, 1_240):
        wd.check(state_path=str(p), fetch=_boom, now=now, alert_cmd=f"cat >> {log}")
    d, ch = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=1_360,
                     alert_cmd=f"cat >> {log}")
    assert d.alert == wd.ALERT_PROBE_RECOVERED and ch == "alert-cmd"
    assert "after 3 consecutive failed probes" in d.message
    saved = json.loads(p.read_text())
    assert saved["probe_failures"] == 0
    assert saved["status"] == wd.ONLINE


def test_probe_failure_over_a_known_outage_keeps_the_outage_and_does_not_rep_page(tmp_path):
    """Blindness over a known-offline runner keeps `offline` and does not re-page `down`."""
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"status": wd.OFFLINE, "since": 1_000, "last_alert": wd.ALERT_DOWN}))
    d, _ = wd.check(state_path=str(p), fetch=_boom, now=1_120, alert_cmd="false")
    assert d.alert is None
    saved = json.loads(p.read_text())
    assert saved["status"] == wd.OFFLINE and saved["since"] == 1_000
    assert saved["probe_failures"] == 1


def test_threshold_is_configurable(tmp_path):
    p = tmp_path / "s.json"
    d, _ = wd.check(state_path=str(p), fetch=_boom, now=1_000,
                    alert_cmd=f"cat >> {tmp_path}/a.txt", probe_alert_after=1)
    assert d.alert == wd.ALERT_PROBE


def test_cli_reports_the_failure_count_and_keeps_exit_2(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    assert wd.main(["--check", "--state", state, "--alert-cmd", "true"], fetch=_boom) == 2
    err = capsys.readouterr().err
    assert "cannot read the runners API" in err
    assert "1 consecutive failure(s)" in err
    assert "alerting at 3" in err


def test_dry_run_never_writes_probe_state(tmp_path):
    p = tmp_path / "s.json"
    wd.check(state_path=str(p), fetch=_boom, now=1_000, dry_run=True)
    assert not p.exists()


# ── window × LAN probe ────────────────────────────────────────────────────
# The window and the LAN probe have to agree on the case where the runner is
# healthy and its address is not. A held `lan-down` is still true at window
# close, so it must be SENT then — not dropped for the runner being online,
# which is the silence the LAN probe was added to end.

def test_a_lan_alert_held_in_a_window_is_sent_when_it_closes(tmp_path):
    p = tmp_path / "state.json"
    alerts = tmp_path / "alerts.txt"
    cmd = f"cat >> {alerts}"
    online = lambda _r: [ONLINE_ROW]       # noqa: E731
    up = lambda: wd.LAN_UP                 # noqa: E731
    down = lambda: wd.LAN_DOWN             # noqa: E731

    # tick 1: healthy runner, healthy address, before the window
    wd.check(state_path=str(p), fetch=online, lan_probe=up, now=1_000, alert_cmd=cmd)

    # tick 2: the address dies inside the window -> held, owed, nothing sent
    window = _window_around(1_060)
    d1, ch1 = wd.check(state_path=str(p), fetch=online, lan_probe=down, now=1_060,
                       maintenance=window, alert_cmd=cmd)
    assert d1.alert is None and ch1 == ""
    assert "holding the lan-down alert" in d1.message
    saved = json.loads(p.read_text())
    assert saved["status"] == wd.ONLINE
    assert saved["pending_alert"] == wd.ALERT_LAN_DOWN
    assert not alerts.exists(), "a held alert must not be delivered"

    # tick 3: a later in-window sample keeps the debt and says so, even though
    # the runner is ONLINE (this is the shape the runner-down rule missed)
    d2, ch2 = wd.check(state_path=str(p), fetch=online, lan_probe=down, now=1_120,
                       maintenance=window, alert_cmd=cmd)
    assert d2.alert is None and ch2 == ""
    assert "still holding the lan-down alert" in d2.message
    assert json.loads(p.read_text())["pending_alert"] == wd.ALERT_LAN_DOWN

    # tick 4: window closed, runner still online, address still dead -> one page
    d3, ch3 = wd.check(state_path=str(p), fetch=online, lan_probe=down, now=1_060 + 3_600,
                       maintenance=window, alert_cmd=cmd)
    assert d3.alert == wd.ALERT_LAN_DOWN and ch3 == "alert-cmd"
    assert "LAN path is still down" in d3.message
    assert "DEAD on the LAN" in d3.message
    assert "pending_alert" not in json.loads(p.read_text())
    assert alerts.read_text().count("DEAD on the LAN") == 1


def test_a_lan_recovery_inside_the_window_leaves_no_debt(tmp_path):
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"status": wd.ONLINE, "since": 500, "lan": wd.LAN_UP,
                             "lan_since": 500, "checked_at": 900}))
    window = _window_around(1_060)

    d1, _ = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW],
                     lan_probe=lambda: wd.LAN_DOWN, now=1_060,
                     maintenance=window, alert_cmd="false")
    assert d1.alert is None
    assert json.loads(p.read_text())["pending_alert"] == wd.ALERT_LAN_DOWN

    # the address comes back inside the window: a held recovery is the page the
    # window exists to prevent, and the debt it covered is no longer true
    d2, _ = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW],
                     lan_probe=lambda: wd.LAN_UP, now=1_120,
                     maintenance=window, alert_cmd="false")
    assert d2.alert is None
    assert "pending_alert" not in json.loads(p.read_text())


# ── delivery is part of the transition, not an afterthought ────────────────
# A notice nobody received must not be consumed: the recorded verdict has to
# stay where it was so the next tick re-sends the same transition. Before this,
# a failed send raised out of check(), exited 1, and the unit's
# SuccessExitStatus=0 1 reported the tick as successful — a lost notice looked
# exactly like a delivered down-alert.

def _replay(tmp_path, ticks, monkeypatch):
    """Drive check() over (status, lan) ticks; return the titles actually sent."""
    sent = []
    state = str(tmp_path / "s.json")

    def fake_notify(message, *, webhook_url=None, alert_cmd=None, forum=False,
                    title=wd.DEFAULT_ALERT_TITLE, dry_run=False):
        sent.append(title)
        return "assembly"

    monkeypatch.setattr(wd, "notify", fake_notify)
    for i, (status, lan) in enumerate(ticks):
        fetch = (lambda _r, s=status: [ONLINE_ROW] if s == wd.ONLINE else [OFFLINE_ROW])
        wd.check(state_path=state, fetch=fetch, lan_probe=lambda l=lan: l,
                 now=1_000 + i * 60, alert_cmd="cat >/dev/null")
    return sent


def test_a_failed_delivery_does_not_consume_the_transition(tmp_path):
    p = tmp_path / "s.json"
    wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=1_000,
             alert_cmd="cat >/dev/null")
    before = p.read_text()

    d, ch = wd.check(state_path=str(p), fetch=lambda _r: [OFFLINE_ROW], now=1_100,
                     alert_cmd="exit 7")
    assert d.alert == wd.ALERT_DOWN
    assert d.delivery_error and "exit status 7" in d.delivery_error
    assert ch == ""
    assert p.read_text() == before, "a failed send must not advance the recorded verdict"

    # The next tick still sees offline-after-online, so it sends it again.
    d2, ch2 = wd.check(state_path=str(p), fetch=lambda _r: [OFFLINE_ROW], now=1_200,
                       alert_cmd="cat >/dev/null")
    assert d2.alert == wd.ALERT_DOWN and ch2 == "alert-cmd"
    assert json.loads(p.read_text())["status"] == wd.OFFLINE


def test_a_failed_recovery_delivery_is_retried_on_the_next_tick(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"status": wd.OFFLINE, "since": 900, "lan": wd.LAN_UP,
                             "lan_since": 900, "last_alert": wd.ALERT_DOWN}))
    before = p.read_text()

    d, _ = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW],
                    lan_probe=lambda: wd.LAN_UP, now=1_000, alert_cmd="false")
    assert d.alert == wd.ALERT_RECOVERED and d.delivery_error
    assert p.read_text() == before

    d2, ch2 = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW],
                       lan_probe=lambda: wd.LAN_UP, now=1_060,
                       alert_cmd="cat >/dev/null")
    assert d2.alert == wd.ALERT_RECOVERED and ch2 == "alert-cmd"
    assert json.loads(p.read_text())["status"] == wd.ONLINE


def test_cli_exit_3_when_the_alert_could_not_be_delivered(tmp_path, capsys):
    state = tmp_path / "s.json"
    rc = wd.main(["--check", "--state", str(state), "--no-lan-probe",
                  "--alert-cmd", "exit 1"],
                 fetch=lambda _r: [OFFLINE_ROW])
    assert rc == 3, "a delivery failure is not a successful tick"
    err = capsys.readouterr().err
    assert "NOT delivered" in err and "retries" in err
    assert not state.exists()


def test_replay_of_the_real_1927_2010_sequence(tmp_path, monkeypatch):
    """The journal's ticks for 19:27Z-20:10Z, replayed through check().

    Real transitions: down 19:27:38, back 19:37:51, down 20:06:16 (LAN down
    with it), back 20:10:14. Four transitions, four notices — and both
    recoveries must carry the recovery title, which is exactly the 19:37:51Z
    notice that reached the forum under the down title.
    """
    ticks = [(wd.ONLINE, wd.LAN_UP),
             (wd.OFFLINE, wd.LAN_UP), (wd.OFFLINE, wd.LAN_UP), (wd.OFFLINE, wd.LAN_UP),
             (wd.ONLINE, wd.LAN_UP), (wd.ONLINE, wd.LAN_UP), (wd.ONLINE, wd.LAN_UP),
             (wd.OFFLINE, wd.LAN_DOWN), (wd.OFFLINE, wd.LAN_DOWN),
             (wd.ONLINE, wd.LAN_UP), (wd.ONLINE, wd.LAN_UP)]
    titles = _replay(tmp_path, ticks, monkeypatch)
    print("\nreplayed 19:27Z-20:10Z titles:", titles)
    assert titles == [wd.ALERT_TITLES[wd.ALERT_DOWN],
                      wd.ALERT_TITLES[wd.ALERT_RECOVERED],
                      wd.ALERT_TITLES[wd.ALERT_DOWN],
                      wd.ALERT_TITLES[wd.ALERT_RECOVERED]]


def test_rapid_flap_emits_exactly_one_notice_per_transition(tmp_path, monkeypatch):
    flap = [wd.ONLINE, wd.OFFLINE, wd.ONLINE, wd.OFFLINE,
            wd.ONLINE, wd.OFFLINE, wd.ONLINE]
    titles = _replay(tmp_path, [(s, wd.LAN_UP) for s in flap], monkeypatch)
    print("\nrapid-flap titles:", titles)
    expected = [wd.ALERT_TITLES[wd.ALERT_DOWN], wd.ALERT_TITLES[wd.ALERT_RECOVERED]] * 3
    assert titles == expected, "one notice per transition, in both directions"


def test_a_failed_blindness_alert_is_retried_without_advancing_the_counter(tmp_path):
    """The blindness alert obeys the same contract: no send, no progress."""
    p = tmp_path / "s.json"
    boom = lambda _r: (_ for _ in ()).throw(RuntimeError("api down"))   # noqa: E731
    d1, _ = wd.check(state_path=str(p), fetch=boom, now=1_000,
                     probe_alert_after=2, alert_cmd="cat >/dev/null")
    assert d1.alert is None and d1.probe_failures == 1
    before = p.read_text()

    d2, _ = wd.check(state_path=str(p), fetch=boom, now=1_060,
                     probe_alert_after=2, alert_cmd="exit 3")
    assert d2.alert == wd.ALERT_PROBE and d2.delivery_error
    assert p.read_text() == before, "a failed send must not count as the blindness alert"

    d3, ch3 = wd.check(state_path=str(p), fetch=boom, now=1_120,
                       probe_alert_after=2, alert_cmd="cat >/dev/null")
    assert d3.alert == wd.ALERT_PROBE and ch3 == "alert-cmd"


# ── multi-address LAN probe (2026-11-28) ──────────────────────────────────
#
# vanadium gained a wired address beside its Wi-Fi one. Probing only the Wi-Fi
# address paged "online but DEAD on the LAN" during an 802.11 re-association
# while the host was healthy on the wire, so the probe now takes a list and ANY
# answer counts as up. These pin both directions: one dead leg is not a page,
# and a dual-leg failure still is.

WIRED = "192.168.1.129"
WIFI = "192.168.1.209"



def _json_tail(out: str) -> str:
    """The JSON payload, past the "[dry-run] would alert ..." preamble."""
    return out[out.index("{"):]

def _connect_ok(*up_hosts):
    """A connect() stand-in: succeeds for the named hosts, refuses the others."""
    def connect(host, port, timeout):
        if host in up_hosts:
            return contextlib.nullcontext()
        raise OSError(f"{host}:{port} connection refused (stand-in)")
    return connect


def test_probe_lan_any_is_up_when_both_legs_answer():
    verdict, answered = wd.probe_lan_any([WIRED, WIFI], 22, 1.0,
                                         connect=_connect_ok(WIRED, WIFI))
    assert verdict == wd.LAN_UP
    assert answered == (f"{WIRED}:22", f"{WIFI}:22")


def test_probe_lan_any_is_up_when_only_the_wired_leg_answers():
    # The regression this change exists for: wlan0 dropped, eth0 healthy.
    verdict, answered = wd.probe_lan_any([WIRED, WIFI], 22, 1.0, connect=_connect_ok(WIRED))
    assert verdict == wd.LAN_UP
    assert answered == (f"{WIRED}:22",)


def test_probe_lan_any_is_up_when_only_the_wifi_leg_answers():
    verdict, answered = wd.probe_lan_any([WIRED, WIFI], 22, 1.0, connect=_connect_ok(WIFI))
    assert verdict == wd.LAN_UP
    assert answered == (f"{WIFI}:22",)


def test_probe_lan_any_is_down_only_when_every_address_fails():
    verdict, answered = wd.probe_lan_any([WIRED, WIFI], 22, 1.0, connect=_connect_ok())
    assert verdict == wd.LAN_DOWN
    assert answered == ()


def test_probe_lan_any_accepts_a_single_address_list():
    # The old invocation passed one host; a one-element list must behave the same.
    assert wd.probe_lan_any(["10.0.0.9"], 2222, 1.0, connect=_connect_ok("10.0.0.9"))[0] == wd.LAN_UP
    assert wd.probe_lan_any(["10.0.0.9"], 2222, 1.0, connect=_connect_ok())[0] == wd.LAN_DOWN


def test_default_probe_list_leads_with_the_wired_address():
    assert wd.LAN_HOSTS[0] == WIRED, "the wired leg is the one DNS/ssh/backups use today"
    assert WIFI in wd.LAN_HOSTS
    assert wd.LAN_TARGET == f"{WIRED}:22, {WIFI}:22"


def test_one_dead_leg_keeps_the_run_green_and_names_what_answered(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    rc = wd.main(["--check", "--state", state, "--dry-run",
                  "--lan-host", f"{WIRED},{WIFI}"],
                 fetch=lambda _r: [ONLINE_ROW],
                 lan_probe=lambda: (wd.LAN_UP, (f"{WIRED}:22",)))
    out = capsys.readouterr().out
    assert rc == 0
    assert "lan=up" in out
    assert f"answered={WIRED}:22" in out
    assert f"of {WIRED}:22, {WIFI}:22" in out
    assert "alert=" not in out


def test_both_legs_down_pages_and_names_every_address_tried(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    rc = wd.main(["--check", "--state", state, "--dry-run", "--json",
                  "--lan-host", f"{WIRED},{WIFI}"],
                 fetch=lambda _r: [ONLINE_ROW], lan_probe=lambda: (wd.LAN_DOWN, ()))
    payload = json.loads(_json_tail(capsys.readouterr().out))
    assert rc == 1
    assert payload["lan"] == "down"
    assert payload["alert"] == wd.ALERT_LAN_DOWN
    assert payload["lan_targets"] == f"{WIRED}:22, {WIFI}:22"
    assert payload["lan_answered"] == []
    assert WIRED in payload["message"] and WIFI in payload["message"]
    assert "all of them failed at once" in payload["message"]


def test_single_host_invocation_still_pins_one_target(tmp_path, capsys):
    state = str(tmp_path / "s.json")
    rc = wd.main(["--check", "--state", state, "--dry-run", "--json",
                  "--lan-host", "10.0.0.9", "--lan-port", "2222"],
                 fetch=lambda _r: [ONLINE_ROW], lan_probe=lambda: (wd.LAN_DOWN, ()))
    payload = json.loads(_json_tail(capsys.readouterr().out))
    assert rc == 1
    assert payload["lan_targets"] == "10.0.0.9:2222"
    assert WIFI not in payload["message"]


def test_state_records_which_address_answered(tmp_path):
    p = tmp_path / "s.json"
    d, _ = wd.check(state_path=str(p), fetch=lambda _r: [ONLINE_ROW], now=1_000,
                    alert_cmd="true", lan_probe=lambda: (wd.LAN_UP, (f"{WIRED}:22",)))
    assert d.lan == wd.LAN_UP and d.lan_answered == (f"{WIRED}:22",)
    assert json.loads(p.read_text())["lan_answered"] == [f"{WIRED}:22"]
