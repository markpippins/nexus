"""The attestation-preflight timer pair: it parses, it fires daily, and its
check can actually go red.

Three separate claims, each one a way the unit could be useless:

  * the unit files parse and reference each other — a timer that names the wrong
    service silently schedules nothing;
  * the cadence is daily — `OnCalendar=` is easy to get subtly right-looking and
    wrong (a bare `07:05:00` without `*-*-*`, a monthly expression);
  * `--selftest` exits 0 on the current tree AND exits 1 when a fixture's
    expected result changes. The second half is the point: a self-check that
    cannot fail is a green light wired to nothing.

Hermetic: configparser on the repo files, one subprocess for the check, temp
directories for the negative cases. No installation, no systemd mutation.
"""

import configparser
import importlib.util
import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BIN = REPO / "bin"
SERVICE = BIN / "attestation-preflight.service"
TIMER = BIN / "attestation-preflight.timer"
SCRIPT = BIN / "attestation_preflight.py"
FIXTURES = BIN / "fixtures" / "attestation-preflight"

_spec = importlib.util.spec_from_file_location("attestation_preflight", SCRIPT)
ap = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("attestation_preflight", ap)
_spec.loader.exec_module(ap)


def _unit(path: Path) -> configparser.ConfigParser:
    # interpolation=None: ExecStart carries `%h`, which configparser would try
    # to interpolate as `%(h)s` and reject.
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.optionxform = str
    cp.read(path, encoding="utf-8")
    return cp


# ── the unit files ──────────────────────────────────────────────────────────


def test_both_unit_files_exist_and_parse():
    for path in (SERVICE, TIMER):
        assert path.exists(), f"{path.name} is missing"
        assert _unit(path).sections, f"{path.name} has no sections"


def test_service_runs_the_selftest_as_a_oneshot():
    service = _unit(SERVICE)["Service"]
    assert service["Type"].strip() == "oneshot"
    exec_start = service["ExecStart"]
    assert "bin/attestation_preflight.py" in exec_start
    assert exec_start.rstrip().endswith("--selftest"), (
        "the unit must run the fixture matrix, not wait for a draft: "
        f"{exec_start!r}")
    assert "TimeoutStartSec" in service


def test_timer_names_its_service_and_fires_daily():
    cp = _unit(TIMER)
    timer = cp["Timer"]
    assert timer["Unit"].strip() == SERVICE.name
    calendar = timer["OnCalendar"].strip()
    # Daily means: every day field, then a time. `*-*-* HH:MM:SS` is the house
    # form for the morning cluster; a fixed date or a weekday list is not daily.
    assert calendar.startswith("*-*-* "), (
        f"OnCalendar={calendar!r} is not a daily expression")
    assert ":" in calendar.split(" ", 1)[1], calendar
    assert timer.get("Persistent").strip().lower() == "true", (
        "a missed morning must not mean a skipped day")
    assert cp["Install"]["WantedBy"].strip() == "timers.target"


def test_service_installs_into_default_target():
    assert _unit(SERVICE)["Install"]["WantedBy"].strip() == "default.target"


def test_the_documented_install_steps_point_at_these_files():
    """The header is the only install instruction; it must name both files."""
    header = SERVICE.read_text(encoding="utf-8").split("[Unit]", 1)[0]
    assert "bin/attestation-preflight.service" in header
    assert "bin/attestation-preflight.timer" in header
    assert "systemctl --user enable --now attestation-preflight.timer" in header


# ── the check the unit runs ─────────────────────────────────────────────────


def test_the_check_exits_zero_on_the_current_tree():
    ran = subprocess.run([sys.executable, str(SCRIPT), "--selftest"],
                         capture_output=True, text=True, cwd=str(REPO))
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "self-check: PASS" in ran.stdout


def test_the_default_matrix_pins_all_three_directions():
    expects = {}
    for path in sorted(FIXTURES.glob("*.json")):
        expects[path.name] = json.loads(path.read_text(encoding="utf-8"))["expect"]
    assert set(expects.values()) == {"PASS", "WARN", "FAIL"}, expects


def test_a_fixture_whose_expectation_changed_fails_the_check():
    """The direction that matters: the self-check must be able to go red."""
    with tempfile.TemporaryDirectory() as tmp:
        good = json.loads((FIXTURES / "clean-v2.json").read_text(encoding="utf-8"))
        good["expect"] = "FAIL"  # a clean row must not be judged a refusal
        (Path(tmp) / "wrong.json").write_text(json.dumps(good), encoding="utf-8")
        code, lines = ap.selftest(Path(tmp))
    assert code == 1, lines
    assert any("expected FAIL, tool reached PASS" in line for line in lines), lines


def test_an_empty_matrix_is_not_a_pass():
    with tempfile.TemporaryDirectory() as empty:
        code, lines = ap.selftest(Path(empty))
    assert code == 2, lines
    assert any("not a pass" in line for line in lines), lines
