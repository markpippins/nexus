"""Hermetic tests for bin/check_advisories.py.

No network, no OSV, no repository scan: every case builds an offline report
(`{components, results}`) and a temporary allowlist, then runs the CLI. That is
exactly the surface the nightly job depends on, so a failure here means a green
scheduled run would be lying.

The three directions pinned:
  * allowlisted / clean            → exit 0
  * a new advisory, an expired waiver, a stale waiver → exit 1
  * nothing scanned, a short answer, an unreadable allowlist → exit 2

Exit 2 is the vacuous-pass direction: "the scan did not happen" must never be
reported as "the tree is clean".
"""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BIN = REPO / "bin"

_spec = importlib.util.spec_from_file_location("check_advisories", BIN / "check_advisories.py")
ca = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("check_advisories", ca)
_spec.loader.exec_module(ca)

JASYPT = "GHSA-jgj7-c8vj-w563"
NEW_ID = "GHSA-0000-0000-0000"

ALLOWLISTED = {
    "id": JASYPT,
    "ecosystem": "Maven",
    "package": "com.github.ulisesbocchio:jasypt-spring-boot-starter",
    "reason": "not reachable: no salt generator configured",
    "owner": "engineer",
    "review_by": "2099-12-31",
    "record": "9720e9bb",
}


def _component(name="com.github.ulisesbocchio:jasypt-spring-boot-starter",
               version="3.0.5", ecosystem="Maven"):
    return {"ecosystem": ecosystem, "name": name, "version": version, "source": "pom.xml"}


def _write(tmp, payload, name):
    path = Path(tmp) / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _allowlist(tmp, entries):
    return _write(tmp, {"why": "test", "entries": entries}, "allowlist.json")


def _run(report_path, allowlist_path):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ca.main(["--report", report_path, "--allowlist", allowlist_path])
    return code, out.getvalue(), err.getvalue()


# ── the clean direction ──────────────────────────────────────────────────────


def test_allowlisted_advisory_exits_zero():
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [_component()],
                              "results": [{"vulns": [{"id": JASYPT}]}]}, "r.json")
        code, out, _ = _run(report, _allowlist(tmp, [ALLOWLISTED]))
    assert code == 0, out
    assert "PASS" in out and "1 advisories, all allowlisted" in out


def test_no_advisories_exits_zero():
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [_component()], "results": [{}]}, "r.json")
        code, out, _ = _run(report, _allowlist(tmp, []))
    assert code == 0, out
    assert "0 advisories" in out


def test_entry_for_an_unscanned_ecosystem_is_not_stale():
    """--npm is off by default; its waivers must not fail a Maven-only run."""
    npm_entry = dict(ALLOWLISTED, ecosystem="npm", package="tar",
                     id="GHSA-25mm-r35j-6hgm")
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [_component()],
                              "results": [{"vulns": [{"id": JASYPT}]}]}, "r.json")
        code, out, _ = _run(report, _allowlist(tmp, [ALLOWLISTED, npm_entry]))
    assert code == 0, out


# ── the leaking directions ───────────────────────────────────────────────────


def test_a_new_advisory_exits_nonzero():
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {
            "components": [_component(), _component(name="tar", version="7.5.22",
                                                    ecosystem="npm")],
            "results": [{"vulns": [{"id": JASYPT}]}, {"vulns": [{"id": NEW_ID}]}],
        }, "r.json")
        code, out, _ = _run(report, _allowlist(tmp, [ALLOWLISTED]))
    assert code == 1, out
    assert NEW_ID in out and "1 new" in out


def test_an_expired_waiver_exits_nonzero():
    expired = dict(ALLOWLISTED, review_by="2000-01-01")
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [_component()],
                              "results": [{"vulns": [{"id": JASYPT}]}]}, "r.json")
        code, out, _ = _run(report, _allowlist(tmp, [expired]))
    assert code == 1, out
    assert "EXPIRED" in out


def test_a_stale_waiver_exits_nonzero():
    """The ratchet: a waiver whose advisory disappeared is a claim that is no
    longer true, so it must be deleted in the same PR that removed the cause."""
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [_component()], "results": [{}]}, "r.json")
        code, out, _ = _run(report, _allowlist(tmp, [ALLOWLISTED]))
    assert code == 1, out
    assert "STALE" in out


def test_the_same_advisory_at_two_versions_needs_one_entry():
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {
            "components": [_component(version="3.0.5"), _component(version="4.0.4")],
            "results": [{"vulns": [{"id": JASYPT}]}, {"vulns": [{"id": JASYPT}]}],
        }, "r.json")
        code, out, _ = _run(report, _allowlist(tmp, [ALLOWLISTED]))
    assert code == 0, out


# ── the vacuous-pass direction (exit 2) ──────────────────────────────────────


def test_a_report_with_no_components_is_an_error_not_a_pass():
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [], "results": []}, "r.json")
        code, out, err = _run(report, _allowlist(tmp, [ALLOWLISTED]))
    assert code == 2, out
    assert "cannot read report" in err or "empty" in err


def test_a_short_answer_is_an_error_not_a_pass():
    """Fewer results than components must never read as 'the rest are clean'."""
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [_component(), _component(version="4.0.4")],
                              "results": [{}]}, "r.json")
        code, _, err = _run(report, _allowlist(tmp, [ALLOWLISTED]))
    assert code == 2, err
    assert "2 components but 1 results" in err


def test_a_missing_allowlist_is_an_error():
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [_component()], "results": [{}]}, "r.json")
        code, _, err = _run(report, str(Path(tmp) / "absent.json"))
    assert code == 2, err
    assert "cannot read allowlist" in err


def test_an_allowlist_entry_without_owner_or_date_is_an_error():
    broken = {k: v for k, v in ALLOWLISTED.items() if k not in ("owner", "review_by")}
    with tempfile.TemporaryDirectory() as tmp:
        report = _write(tmp, {"components": [_component()],
                              "results": [{"vulns": [{"id": JASYPT}]}]}, "r.json")
        code, _, err = _run(report, _allowlist(tmp, [broken]))
    assert code == 2, err
    assert "missing owner" in err


# ── discovery: what a scan actually looked at ────────────────────────────────


def test_pom_components_use_literal_versions_and_count_the_rest():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "jvm" / "a").mkdir(parents=True)
        (root / "jvm" / "a" / "pom.xml").write_text("""
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <dependencyManagement><dependencies>
    <dependency><groupId>g</groupId><artifactId>managed</artifactId><version>1.2.3</version></dependency>
  </dependencies></dependencyManagement>
  <dependencies>
    <dependency><groupId>g</groupId><artifactId>pinned</artifactId><version>4.5.6</version></dependency>
    <dependency><groupId>g</groupId><artifactId>from-bom</artifactId></dependency>
    <dependency><groupId>g</groupId><artifactId>property</artifactId><version>${x.version}</version></dependency>
  </dependencies>
</project>""", encoding="utf-8")
        components, manifests, unresolved = ca.load_pom_components(root)
    names = {(c["name"], c["version"]) for c in components}
    assert names == {("g:managed", "1.2.3"), ("g:pinned", "4.5.6")}
    assert unresolved == 2, "BOM and ${property} versions must be counted, not guessed"
    assert manifests == ["jvm/a/pom.xml"]


def test_npm_components_resolve_through_the_lockfile():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ui = root / "angular" / "x"
        ui.mkdir(parents=True)
        (ui / "package.json").write_text(json.dumps(
            {"dependencies": {"pinned": "^1.0.0", "unlocked": "^2.0.0"}}), encoding="utf-8")
        (ui / "package-lock.json").write_text(json.dumps(
            {"packages": {"node_modules/pinned": {"version": "1.0.9"}}}), encoding="utf-8")
        components, manifests, unresolved = ca.load_npm_components(root)
    assert [(c["name"], c["version"]) for c in components] == [("pinned", "1.0.9")]
    assert unresolved == 1
    assert manifests == ["angular/x/package.json"]


def test_dedupe_collapses_one_package_in_many_manifests():
    a = _component()
    b = dict(_component(), source="other/pom.xml")
    assert len(ca.dedupe([a, b])) == 1


# ── the shipped allowlist ────────────────────────────────────────────────────


def test_shipped_allowlist_parses_and_is_not_expired():
    from datetime import date

    entries = ca.load_allowlist(ca.ALLOWLIST)
    assert entries, "the shipped allowlist must not be empty"
    jasypt = next(e for e in entries if e["id"] == JASYPT)
    assert jasypt["review_by"] >= date.today().isoformat(), (
        "the jasypt closure has passed its re-review date — re-check the "
        "evidence in record 9720e9bb and either re-date it or fix the dependency")
    assert "not applicable" in jasypt["reason"].lower()


def test_the_canary_target_is_still_affected_by_its_advisory():
    """The canary id must stay the id OSV answers for that version, or every
    nightly run fails for the wrong reason (see --no-canary)."""
    assert ca.CANARY["expect"] == JASYPT
    assert ca.CANARY["version"] == "3.0.5"
