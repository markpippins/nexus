"""Repo-wide systemd OnFailure= guard and versioned kernel drop-in invariants.

Extracted from the retired deploy-pin-drift-alarm test suite (Plan #8261681
Slice 2A) so that retiring deploy-pin-drift-alarm.{service,timer} and its
watchdog never weakens repo-wide systemd unit safety checks:

  - NoOnFailureRoutingTest: every repo unit that exits non-zero for a normal
    verdict carries a `# VERDICT-EXIT:` marker and must NEVER wire OnFailure=
    (see #1208). Only START_FAILURE_ROUTES may carry OnFailure=.
  - VersionedDropinTest: bin/conduit-kernel.service.d/lilac-shadow.conf stays
    the versioned source of truth for the live kernel drop-in and references
    fleet-release.timer (bin/nexus-reconcile-host.py).

Run:
  python3 -m pytest bin/tests/test_systemd_onfailure_guard.py -v
"""
from __future__ import annotations

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BIN = REPO_ROOT / "bin"
DROPIN = BIN / "conduit-kernel.service.d" / "lilac-shadow.conf"

USER_UNIT_PREFIX = "Source of truth for ~/.config/systemd/user/"


def _parse_unit(path: pathlib.Path) -> dict[str, list[tuple[str, str]]]:
    """Minimal unit parser: section -> list of (key, value)."""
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


class VersionedDropinTest(unittest.TestCase):
    def test_header_names_the_installed_path_and_the_deploy_step(self) -> None:
        text = DROPIN.read_text(encoding="utf-8")
        self.assertIn(
            USER_UNIT_PREFIX + "conduit-kernel.service.d/lilac-shadow.conf", text
        )
        self.assertIn("cp bin/conduit-kernel.service.d/lilac-shadow.conf", text)
        self.assertIn("systemctl --user daemon-reload", text)

    def test_pin_history_is_inside_the_versioned_copy(self) -> None:
        text = DROPIN.read_text(encoding="utf-8")
        for commit in ("4823c435", "9eca6e4d", "318d9ea8", "39898886"):
            self.assertIn(commit, text, f"{commit} is part of the pin history")
        self.assertIn("#8261650", text)
        self.assertIn("deploy/lilac-pin-318d9ea8-receipt-issued", text)

    def test_service_section_is_the_live_kernel_wiring(self) -> None:
        sections = _parse_unit(DROPIN)
        self.assertEqual(set(sections), {"Service"})
        self.assertEqual(
            sections["Service"],
            [
                ("WorkingDirectory", "/home/codex/deploy/lilac-shadow/python/conduit"),
                (
                    "Environment",
                    "PYTHONPATH=/home/codex/deploy/lilac-shadow/python/conduit",
                ),
                ("Environment", "CONDUIT_LILAC_SHADOW=1"),
            ],
        )

    def test_references_fleet_release_reconciler(self) -> None:
        text = DROPIN.read_text(encoding="utf-8")
        self.assertIn("fleet-release.timer", text)
        self.assertIn("bin/nexus-reconcile-host.py", text)


class NoOnFailureRoutingTest(unittest.TestCase):
    """Non-zero verdict exits are not unit crashes — nothing may wire OnFailure= to them.

    systemd fires OnFailure= on any non-zero exit, so a route on a verdict-exiting
    unit would fire on every finding rather than on a start failure. Measured
    2026-12-12 on mongo-backup-drift (#1208): its watchdog exited 1 for a stall,
    every stall ran the "checker is missing" unit, and only that unit's
    ConditionPathExists= stopped a false incident.

    The scope is every repo unit. Any unit whose own comment says a non-zero exit
    is the normal result of a completed check (or masks non-zero codes via
    SuccessExitStatus=) must carry a `# VERDICT-EXIT:` marker and be listed in
    GUARDED. This class fails when a guarded unit gains an OnFailure= route, when
    an unmarked unit claims a verdict exit, and when any unit outside
    START_FAILURE_ROUTES wires OnFailure= at all.
    """

    # Units that exit non-zero for a normal verdict: rel path -> the verdict.
    GUARDED = {
        "bin/fleet-release.service": "exit 2 = reconcile failed/halted, exit 3 = lock busy, exit 4 = release halted",
        "bin/inbox-pointer-watchdog.service": "exit 1 = mail waiting behind a stale watermark",
        "bin/jetstream-unconsumed-monitor.service": "exit 1 = alert-worthy stream, exit 2 = could not check",
        "bin/landed-digest-guard.service": "exit 2/3/4 = missing, parity drift, queued pending",
        "bin/metadata-namespace-tripwire.service": "exit 1 = a legacy metadata key came back",
        "bin/nexus-helium-core-probe.service": "exit 1 = target unhealthy (the probe did its job)",
        "bin/vanadium-runner-watchdog.service": "exit 1 = runner down and the alert was delivered",
        "bin/role-surface-verify.service": "exit 1 = roles.json and the live system disagree",
        "bin/prune-merged-worktrees.service": "exit 1/3 = the guard kept a worktree and said so",
        "bin/reconcile-blueprint-status.service": "exit 1 = blueprint drift left over",
        "bin/write-queue-buffer-drain.service": "exit 1 = stream gate refused, exit 3 = another drain running",
        "config/systemd/endpoint-heartbeat.service": "exit 1 = heartbeat failures are data",
        "config/systemd/session1-minutes.service": "exit 2 = pre-window refusal by design",
    }

    # The only repo units allowed to carry OnFailure=: they route a start
    # failure (203/EXEC, checker missing), never a verdict. Their verdict exits
    # are 0 (see #1208 / #1210).
    START_FAILURE_ROUTES = {
        "config/systemd/mongo-backup-drift.service",
        "config/systemd/mongo-backup-drift-watchdog.service",
    }

    MARKER = "# VERDICT-EXIT:"

    # Comment wording that claims a non-zero exit is a normal outcome. A unit
    # matching this must be guarded, so a new alarm cannot slip in unchecked.
    VERDICT_WORDING = re.compile(
        r"normal verdict|is a FINDING|not a unit failure|is the verdict|not a probe failure",
        re.IGNORECASE,
    )

    def _units(self) -> list[pathlib.Path]:
        return [
            path
            for path in sorted(REPO_ROOT.rglob("*"))
            if path.is_file()
            and path.suffix in (".service", ".timer")
            and ".git" not in path.parts
        ]

    def _onfailure_lines(self, path: pathlib.Path) -> list[str]:
        return [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("OnFailure")
        ]

    def _onfailure_keys(self, path: pathlib.Path) -> list[str]:
        return [
            key
            for section in _parse_unit(path).values()
            for key, _value in section
            if key == "OnFailure"
        ]

    def _masked_nonzero(self, text: str) -> list[str]:
        """Exit codes named by SuccessExitStatus= that are not 0."""
        codes: set[str] = set()
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("SuccessExitStatus="):
                codes.update(line.split("=", 1)[1].split())
        return sorted(code for code in codes if code != "0")

    def test_guarded_units_do_not_wire_onfailure(self) -> None:
        for rel, verdict in self.GUARDED.items():
            path = REPO_ROOT / rel
            with self.subTest(unit=rel):
                self.assertTrue(path.exists(), f"{rel} is gone; update GUARDED")
                self.assertEqual(
                    self._onfailure_lines(path),
                    [],
                    f"{rel} exits non-zero for a normal verdict ({verdict}); "
                    "OnFailure= would fire on every finding, not on a crash. "
                    "Report a real crash from the journal instead (see #1208).",
                )

    def test_the_parsed_units_have_no_onfailure_either(self) -> None:
        for rel in self.GUARDED:
            with self.subTest(unit=rel):
                self.assertEqual(
                    self._onfailure_keys(REPO_ROOT / rel),
                    [],
                    f"{rel} must not route a verdict exit",
                )

    def test_only_the_start_failure_routes_wire_onfailure(self) -> None:
        routed = {
            str(path.relative_to(REPO_ROOT))
            for path in self._units()
            if self._onfailure_keys(path)
        }
        self.assertEqual(
            routed,
            self.START_FAILURE_ROUTES,
            "OnFailure= is for a start failure only (203/EXEC). The mongo-backup-drift "
            "pair routes it for that one case; every other repo unit exits non-zero "
            "for a verdict and must report from the journal instead (see #1208).",
        )

    def test_every_guarded_unit_is_marked(self) -> None:
        for rel in self.GUARDED:
            with self.subTest(unit=rel):
                self.assertIn(
                    self.MARKER,
                    (REPO_ROOT / rel).read_text(encoding="utf-8"),
                    f"{rel} must carry a '{self.MARKER}' comment so the next editor "
                    "sees why OnFailure= is wrong here",
                )

    def test_no_unmarked_unit_claims_a_verdict_exit(self) -> None:
        allowed = set(self.GUARDED) | self.START_FAILURE_ROUTES
        for path in self._units():
            rel = str(path.relative_to(REPO_ROOT))
            text = path.read_text(encoding="utf-8")
            masked = self._masked_nonzero(text)
            if not masked and not self.VERDICT_WORDING.search(text):
                continue
            evidence = (
                "SuccessExitStatus names " + ", ".join(masked)
                if masked
                else "its comment says a verdict exit is normal"
            )
            with self.subTest(unit=rel):
                self.assertIn(
                    rel,
                    allowed,
                    f"{rel} documents a non-zero exit for a normal verdict ({evidence}) "
                    f"but is not guarded. Add a '{self.MARKER}' comment and a GUARDED "
                    "entry here, or drop the claim.",
                )
                if rel in self.GUARDED:
                    self.assertIn(self.MARKER, text)

    def test_fleet_release_comment_warns_against_onfailure(self) -> None:
        text = (REPO_ROOT / "bin" / "fleet-release.service").read_text(encoding="utf-8")
        self.assertIn("NEVER add OnFailure=", text)
        self.assertIn("#1208", text)


if __name__ == "__main__":
    unittest.main()
