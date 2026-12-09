"""The registry in docs/scheduled-checks.md must match the tree.

A list of standing checks that can rot is worse than no list: it reads as
coverage that does not exist. This guard pins both directions:

  positive — every scheduled workflow and every bin/*.timer has a registry row,
             with an owner and a stated failure meaning
  negative — a row for a file that is not there, a cadence that no longer
             matches the file, or a missing failure meaning fails the guard

It also pins the manual-only exception: vanadium-diagnostic.yml is listed as
manual by design AND has no `schedule:` block. Without the second half the
exception would be a comment; with it, scheduling that diagnostic fails here.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REGISTRY = REPO / "docs" / "scheduled-checks.md"
WORKFLOWS = REPO / ".github" / "workflows"
TIMERS = sorted((REPO / "bin").glob("*.timer"))

START, END = "<!-- registry-table:start -->", "<!-- registry-table:end -->"
HEADER = ("Check", "Home", "Cadence", "Owner", "If this job dies")


def _cells(line: str):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _rows():
    text = REGISTRY.read_text(encoding="utf-8")
    body = text.split(START, 1)[1].split(END, 1)[0]
    rows = []
    for line in body.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = _cells(line)
        if tuple(cells) == HEADER or all(set(c) <= set("-: ") for c in cells):
            continue
        assert len(cells) == 5, f"registry row must have 5 cells: {line!r}"
        rows.append(dict(zip(HEADER, cells)))
    return rows


def _home(row):
    path = re.findall(r"`([^`]+)`", row["Home"])
    assert len(path) == 1, f"Home must be exactly one backticked path: {row['Home']!r}"
    return path[0]


def _scheduled_workflows():
    return sorted(p for p in WORKFLOWS.glob("*.yml")
                  if re.search(r"^\s+schedule:", p.read_text(encoding="utf-8"), re.M))


def _timer_schedule(path):
    text = path.read_text(encoding="utf-8")
    return {
        "OnCalendar": re.findall(r"^OnCalendar=(.+)$", text, re.M),
        "OnUnitActiveSec": re.findall(r"^OnUnitActiveSec=(.+)$", text, re.M),
    }


# ── the registry parses ─────────────────────────────────────────────────────


def test_registry_has_rows():
    rows = _rows()
    assert len(rows) >= 25, f"only {len(rows)} rows — the table was truncated"


def test_every_row_names_a_file_that_exists():
    missing = [r["Home"] for r in _rows() if not (REPO / _home(r)).exists()]
    assert missing == [], f"registry names files that do not exist: {missing}"


def test_every_row_states_an_owner_and_a_failure_meaning():
    for row in _rows():
        assert row["Owner"], row
        assert len(row["If this job dies"]) >= 40, (
            f"the failure meaning for {_home(row)} is a placeholder, not a "
            f"consequence: {row['If this job dies']!r}")


def test_no_file_is_registered_twice():
    homes = [_home(r) for r in _rows()]
    assert len(homes) == len(set(homes)), "duplicate registry rows"


# ── coverage: both directions ───────────────────────────────────────────────


def test_every_scheduled_workflow_is_registered():
    registered = {_home(r) for r in _rows()}
    missing = [str(p.relative_to(REPO)) for p in _scheduled_workflows()
               if str(p.relative_to(REPO)) not in registered]
    assert missing == [], (
        f"scheduled workflows with no registry row: {missing} — a check nobody "
        f"listed is a check nobody owns when it goes red")


def test_every_timer_is_registered():
    registered = {_home(r) for r in _rows()}
    missing = [str(p.relative_to(REPO)) for p in TIMERS
               if str(p.relative_to(REPO)) not in registered]
    assert missing == [], f"bin/*.timer files with no registry row: {missing}"


def test_every_registered_timer_has_its_service():
    for row in _rows():
        home = _home(row)
        if not home.endswith(".timer"):
            continue
        timer = REPO / home
        unit = re.search(r"^Unit=(.+)$", timer.read_text(encoding="utf-8"), re.M)
        # A bare `Unit=` name is resolved in bin/, like the installed user unit
        # would resolve it; an absolute path is used as written.
        name = unit.group(1).strip() if unit else home.replace(".timer", ".service")
        service = REPO / (name if "/" in name else "bin/" + name)
        assert service.exists(), f"{home} has no service at {service.relative_to(REPO)}"


# ── cadence must match the file, not a memory of it ─────────────────────────


def test_workflow_cadence_matches_the_cron_in_the_file():
    by_home = {_home(r): r for r in _rows()}
    for path in _scheduled_workflows():
        rel = str(path.relative_to(REPO))
        crons = re.findall(r"cron:\s*'([^']+)'", path.read_text(encoding="utf-8"))
        assert crons, f"{rel} has a schedule: block with no cron"
        for cron in crons:
            assert cron in by_home[rel]["Cadence"], (
                f"{rel}: cron {cron!r} is not in the registry cadence "
                f"{by_home[rel]['Cadence']!r}")


def test_timer_cadence_matches_the_oncalendar_in_the_file():
    by_home = {_home(r): r for r in _rows()}
    for timer in TIMERS:
        rel = str(timer.relative_to(REPO))
        schedule = _timer_schedule(timer)
        cell = by_home[rel]["Cadence"]
        if schedule["OnCalendar"]:
            for value in schedule["OnCalendar"]:
                assert value in cell, (
                    f"{rel}: OnCalendar={value!r} is not in the registry cadence {cell!r}")
        else:
            assert schedule["OnUnitActiveSec"], f"{rel} has neither OnCalendar nor OnUnitActiveSec"
            for value in schedule["OnUnitActiveSec"]:
                assert f"OnUnitActiveSec={value}" in cell, (
                    f"{rel}: interval {value!r} is not in the registry cadence {cell!r}")


# ── the manual-only exception is enforced, not described ────────────────────


def test_manual_only_section_names_vanadium_diagnostic():
    text = REGISTRY.read_text(encoding="utf-8")
    section = text.split("## Manual-only by design", 1)
    assert len(section) == 2, "the manual-only section is gone"
    body = section[1].split("## ", 1)[0]
    assert "vanadium-diagnostic.yml" in body
    assert "human action" in body or "physical" in body


def test_vanadium_diagnostic_is_deliberately_unscheduled():
    path = WORKFLOWS / "vanadium-diagnostic.yml"
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"^\s+schedule:", text, re.M), (
        "vanadium-diagnostic.yml gained a schedule — a queued probe on the "
        "single-slot runner starves the scans it competes with (see the "
        "manual-only rule in docs/scheduled-checks.md)")


def test_every_manual_only_entry_is_actually_unscheduled():
    text = REGISTRY.read_text(encoding="utf-8")
    body = text.split("## Manual-only by design", 1)[1].split("<!-- registry-table:start -->", 1)[0]
    for name in re.findall(r"`([a-z0-9-]+\.yml)`", body):
        path = WORKFLOWS / name
        assert path.exists(), f"manual-only entry {name} does not exist"
        assert not re.search(r"^\s+schedule:", path.read_text(encoding="utf-8"), re.M), (
            f"{name} is listed as manual-only but has a schedule: block")
