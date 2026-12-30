#!/usr/bin/env python3
"""Unit-file invariants for bin/fleet-release.{service,timer} and retirement checks.

Pins Plan #8261681 Slice 2A unit & retirement requirements:
  - bin/fleet-release.service: Type=oneshot, ExecStart invokes
    bin/nexus-reconcile-host.py --scheduled --json, TimeoutStartSec >= 2400,
    SyslogIdentifier=nexus-fleet-release, SuccessExitStatus=0 3 4,
    # VERDICT-EXIT: marker present, and ZERO OnFailure= directives.
  - bin/fleet-release.timer: OnCalendar=*:0/5, RandomizedDelaySec=30s,
    Persistent=true, Unit=fleet-release.service, WantedBy=timers.target.
  - Retired deploy-pin-drift-alarm* units, script, and old test file are gone,
    and docs/scheduled-checks.md registers bin/fleet-release.timer instead.
"""

from __future__ import annotations

import pathlib
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
BIN = REPO_ROOT / "bin"
SERVICE = BIN / "fleet-release.service"
TIMER = BIN / "fleet-release.timer"
SCHEDULED_CHECKS = REPO_ROOT / "docs" / "scheduled-checks.md"

USER_UNIT_PREFIX = "Source of truth for ~/.config/systemd/user/"


def _parse_unit(path: pathlib.Path) -> dict[str, list[tuple[str, str]]]:
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
            continue
        if current is None or "=" not in line:
            continue
        key, _, value = line.partition("=")
        sections[current].append((key.strip(), value.strip()))
    return sections


def _get(sections: dict[str, list[tuple[str, str]]], section: str, key: str) -> list[str]:
    return [v for k, v in sections.get(section, []) if k == key]


class TestFleetReleaseUnits(unittest.TestCase):
    def test_service_unit_contract(self) -> None:
        self.assertTrue(SERVICE.is_file(), "bin/fleet-release.service missing")
        text = SERVICE.read_text(encoding="utf-8")
        sections = _parse_unit(SERVICE)

        self.assertIn(USER_UNIT_PREFIX + "fleet-release.service", text)
        self.assertIn(
            "# VERDICT-EXIT: 2 = reconcile failed/halted, 3 = lock busy, 4 = release halted. Do not add OnFailure=.",
            text,
        )

        # Must NEVER wire OnFailure=
        all_keys = [k for pairs in sections.values() for k, _ in pairs]
        self.assertNotIn("OnFailure", all_keys)

        self.assertEqual(_get(sections, "Service", "Type"), ["oneshot"])
        self.assertEqual(
            _get(sections, "Service", "ExecStart"),
            ["/usr/bin/python3 /home/codex/dev/nexus/bin/nexus-reconcile-host.py --scheduled --json"],
        )
        timeouts = _get(sections, "Service", "TimeoutStartSec")
        self.assertEqual(len(timeouts), 1)
        self.assertGreaterEqual(int(timeouts[0]), 2400)
        self.assertEqual(_get(sections, "Service", "SyslogIdentifier"), ["nexus-fleet-release"])
        self.assertEqual(_get(sections, "Service", "SuccessExitStatus"), ["0 3 4"])

    def test_timer_unit_contract(self) -> None:
        self.assertTrue(TIMER.is_file(), "bin/fleet-release.timer missing")
        text = TIMER.read_text(encoding="utf-8")
        sections = _parse_unit(TIMER)

        self.assertIn(USER_UNIT_PREFIX + "fleet-release.timer", text)
        self.assertEqual(_get(sections, "Timer", "OnCalendar"), ["*:0/5"])
        self.assertEqual(_get(sections, "Timer", "RandomizedDelaySec"), ["30s"])
        self.assertEqual(_get(sections, "Timer", "Persistent"), ["true"])
        self.assertEqual(_get(sections, "Timer", "Unit"), ["fleet-release.service"])
        self.assertEqual(_get(sections, "Install", "WantedBy"), ["timers.target"])

    def test_deploy_pin_drift_alarm_retired_cleanly(self) -> None:
        retired_paths = (
            BIN / "deploy-pin-drift-alarm.py",
            BIN / "deploy-pin-drift-alarm.service",
            BIN / "deploy-pin-drift-alarm.timer",
            BIN / "deploy-pin-drift-alarm-watchdog.service",
            BIN / "deploy-pin-drift-alarm-watchdog.timer",
            BIN / "tests" / "test_deploy_pin_drift_alarm.py",
        )
        for path in retired_paths:
            self.assertFalse(path.exists(), f"{path.relative_to(REPO_ROOT)} should be retired")

        registry = SCHEDULED_CHECKS.read_text(encoding="utf-8")
        self.assertIn("`bin/fleet-release.timer`", registry)
        self.assertNotIn("deploy-pin-drift-alarm.timer", registry)
        self.assertNotIn("deploy-pin-drift-alarm-watchdog.timer", registry)


if __name__ == "__main__":
    unittest.main()
