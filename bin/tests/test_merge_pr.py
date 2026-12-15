"""Hermetic tests for merge_pr.py — pure functions only, no I/O."""

import importlib.util
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "merge_pr.py"
spec = importlib.util.spec_from_file_location("merge_pr", BIN)
merge_pr = importlib.util.module_from_spec(spec)
sys.modules["merge_pr"] = merge_pr
spec.loader.exec_module(merge_pr)


# ── fixtures/helpers ─────────────────────────────────────────────────────

def check(name, status="COMPLETED", conclusion="SUCCESS"):
    return {"name": name, "status": status, "conclusion": conclusion}


NOW_MS = int(time.time() * 1000)

# The default attestation body cites CI runs whose run_json fake (make_fakes
# and evidence_run_json below) reports SUCCESS at the PR head — the contract
# under test since the CI-evidence rule: stated test counts alone are the
# engine's self-attestation and fail the gate.
EVIDENCE_TITLE = "Tester attestation: PR #487 — CI run 36000000001 success"
EVIDENCE_CONTENT = (
    "Verified via service-test-gates. CI runs 36000000001, 36000000002: "
    "gate jobs success at head a8b1dfc6.\n"
    "Engine-reported counts (54/54) were NOT relied on."
)


def rec(rec_id="aaaa1111", role="tester", created_ms=None, tags=None,
        title=None, content=None,
        recordType="assessment"):
    """Default shape = the tester's canonical attestation row (assessment +
    type:approval + status:done), matching real records like b47510d6, and
    citing verifiable CI run references (the post-d7989f31 contract)."""
    return {
        "id": rec_id,
        "role": role,
        "createdAt": NOW_MS - 3600_000 if created_ms is None else created_ms,
        "tags": tags if tags is not None else ["type:approval", "status:done", "pr:487"],
        "title": title if title is not None else EVIDENCE_TITLE,
        "content": content if content is not None else EVIDENCE_CONTENT,
        "recordType": recordType,
    }


def evidence_run_json(*args):
    """Fake `gh api repos/{owner}/{repo}/actions/runs/<id>` for the two
    fixture run IDs: both SUCCESS at head a8b1dfc6…."""
    args = tuple(a for a in args if not str(a).startswith("--jq"))
    q = " ".join(str(a) for a in args)
    if "36000000001" in q:
        return {"c": "success", "s": "a8b1dfc600000000000000000000000000000000"}
    if "36000000002" in q:
        return {"c": "success", "s": "a8b1dfc600000000000000000000000000000000"}
    raise RuntimeError(f"gh api lookup failed: {q}")


# ── gate 2: checks_report ────────────────────────────────────────────────

def test_checks_empty_rollup_fails_closed():
    ok, detail, code = merge_pr.checks_report([])
    assert not ok
    assert "fail closed" in detail


def test_checks_all_success_pass():
    ok, detail, code = merge_pr.checks_report([check("build"), check("sonar")])
    assert ok
    assert "2 checks" in detail


def test_checks_pending_fails():
    ok, detail, code = merge_pr.checks_report([check("build"), check("lint", status="IN_PROGRESS")])
    assert not ok
    assert "not completed" in detail


def test_checks_failed_conclusion_fails():
    ok, detail, code = merge_pr.checks_report([check("build"), check("lint", conclusion="FAILURE")])
    assert not ok
    assert "1 failed check" in detail


def test_checks_skipped_and_neutral_do_not_block():
    ok, _, _ = merge_pr.checks_report([
        check("build"),
        check("optional", conclusion="SKIPPED"),
        check("neutral-thing", conclusion="NEUTRAL"),
    ])
    assert ok


# ── gate 3a: attestation_mentions_pr ─────────────────────────────────────

def test_match_by_pr_tag():
    assert merge_pr.attestation_mentions_pr(rec(tags=["to:tester", "pr:487"]), 487)


def test_match_by_gate_tag():
    """Real tester attestations tag gate:<N> + verdict:approve and carry the PR
    number only in the title (#842-#847 rows). The scan path must match the
    tag itself rather than depend on title text."""
    assert merge_pr.attestation_mentions_pr(
        rec(tags=["type:attestation", "gate:487", "verdict:approve"], title="no number"),
        487,
    )
    # the fixture's default title carries '#487', so silence it here
    assert not merge_pr.attestation_mentions_pr(
        rec(tags=["gate:491"], title="no number"), 487)


def test_match_by_title_number():
    assert merge_pr.attestation_mentions_pr(rec(title="Tester attestation: PR #487 verified"), 487)


def test_match_by_content_number():
    assert merge_pr.attestation_mentions_pr(rec(content="... covering PR #491 rows ..."), 491)


def test_no_word_boundary_false_positive():
    # "#48" must not match PR 487
    assert not merge_pr.attestation_mentions_pr(rec(title="attest #48 things", tags=[]), 487)


def test_unrelated_pr_not_matched():
    assert not merge_pr.attestation_mentions_pr(rec(tags=["pr:487"]), 491)


# ── gate 3b: evaluate_attestation ────────────────────────────────────────

def test_no_attestation_fails():
    records = [rec(role="engineer", title="to:tester — attest PR #487")]
    ok, detail, code = merge_pr.evaluate_attestation(records, 487, NOW_MS)
    assert not ok
    assert "no tester attestation" in detail


def test_non_tester_role_does_not_count():
    records = [rec(role="engineer", title="attest PR #487")]
    ok, _, _ = merge_pr.evaluate_attestation(records, 487, NOW_MS)
    assert not ok


# ── gate 3a: attestation-shape rule (tester finding 84ca2388) ────────────

def test_intent_record_does_not_satisfy_gate3():
    """Regression for the exact #492 reproduction: a tester INTENT row
    (engineering_log, type:status-update) must not count as an attestation."""
    intent = rec(
        rec_id="b8acd611",
        recordType="engineering_log",
        tags=["to:engineer", "type:status-update", "attestations", "pr:492"],
        title="Tester intent: attest PR #491 seed file and PR #492 merge wrapper",
    )
    ok, detail, code = merge_pr.evaluate_attestation([intent], 492, NOW_MS)
    assert not ok
    assert "attestation marker" in detail
    assert "b8acd611" in detail


def test_rejection_finding_does_not_count():
    finding = rec(
        rec_id="84ca2388",
        recordType="inspection",
        tags=["to:engineer", "type:rejection", "status:open", "pr:492"],
        title="Tester finding: PR #492 attestation gate accepts non-attestation records",
    )
    ok, detail, code = merge_pr.evaluate_attestation([finding], 492, NOW_MS)
    assert not ok
    assert "attestation marker" in detail


def test_canonical_attestation_shape_passes():
    head_ms = NOW_MS - 7200_000
    att = rec(
        rec_id="b47510d6",
        recordType="assessment",
        tags=["to:engineer", "type:approval", "status:done", "attestations", "pr:491"],
    )
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 491, head_ms, run_json=evidence_run_json)
    assert ok
    assert "postdates" in detail
    assert "CI run(s) verified" in detail


def test_legacy_type_attestation_tag_passes():
    """Historical tester rows (75d069f8, bf9776e6, c4be406f) attest via an
    explicit type:attestation tag with varying recordTypes."""
    legacy = rec(
        rec_id="75d069f8",
        recordType="report",
        tags=["to:dba", "type:attestation", "attestations", "pr:487"],
    )
    ok, detail, code = merge_pr.evaluate_attestation(
        [legacy], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok
    assert "postdates" in detail


def test_assessment_without_approval_tag_fails():
    almost = rec(tags=["status:done", "pr:487"])
    ok, detail, code = merge_pr.evaluate_attestation([almost], 487, NOW_MS)
    assert not ok
    assert "attestation marker" in detail


def test_is_attestation_record_rejects_missing_recordtype():
    assert not merge_pr.is_attestation_record(
        {"tags": ["type:approval", "status:done"]}
    )
    assert merge_pr.is_attestation_record(
        {"tags": ["type:attestation"], "recordType": "response"}
    )


# ── gate 3: the tester's VERDICT is read (record ebb0a911) ───────────────

def test_rejection_blocks_even_with_verified_ci():
    """Regression for ebb0a911. #726 (#0cc7a949) says "VERDICT: REJECTED" and
    was refused only because it cited no run — a rejection that DOES cite a
    verified run must still never merge."""
    rejected = rec(
        rec_id="0cc7a949",
        content="TESTER VERDICT: REJECTED — sibling majors incoherent.\n" + EVIDENCE_CONTENT,
    )
    ok, detail, code = merge_pr.evaluate_attestation(
        [rejected], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_VERDICT_REJECTED"
    assert "'rejected'" in detail
    assert "rejection is not an approval" in detail


def test_changes_requested_verdict_blocks():
    rejected = rec(content="**Verdict:** changes requested\n" + EVIDENCE_CONTENT)
    ok, detail, code = merge_pr.evaluate_attestation(
        [rejected], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_VERDICT_REJECTED"


def test_approved_verdict_still_passes():
    approved = rec(content="TESTER VERDICT: APPROVED\n" + EVIDENCE_CONTENT)
    ok, detail, code = merge_pr.evaluate_attestation(
        [approved], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok
    assert code is None


def test_absent_verdict_keeps_legacy_behaviour():
    """No verdict line AND no declared contract = the pre-existing shape.
    Those rows were never asked for a verdict; requiring one retroactively
    would manufacture a historical failure (#860/#861 are exactly this shape:
    "CI run N: checks verified success; head SHA verified")."""
    legacy = rec(rec_id="94e304ed", title="Attestation for PR #487",
                 content="CI run 36000000001: CI checks verified success; "
                         "head SHA verified for PR #487")
    ok, detail, code = merge_pr.evaluate_attestation(
        [legacy], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok
    assert code is None


# ── gate 3: policy v2 — a verdict is REQUIRED under the declared contract ─

def _v2(content, tags=None, **kw):
    """An attestation written under policy attestation/v2."""
    return rec(content="policy: attestation/v2\n" + content, tags=tags, **kw)


def test_v2_green_ci_fresh_head_without_verdict_fails_missing():
    """THE test for this change. Machine checks all pass — fresh head, cited
    run verified success at that head — and the gate must still refuse, with
    ATT_VERDICT_MISSING specifically. CI can establish that an observable
    condition held; it cannot establish that a tester exercised judgement.
    Any other refusal reason here would hide the conflation this closes."""
    ok, detail, code = merge_pr.evaluate_attestation(
        [_v2(EVIDENCE_CONTENT)], 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_VERDICT_MISSING"
    assert "states NO verdict" in detail
    assert "not that a tester judged" in detail
    # and it must not be reported as any of the neighbouring conditions
    assert code not in {"ATT_VERDICT_REJECTED", "ATT_NO_CI_EVIDENCE",
                        "ATT_STALE_HEAD", "ATT_VERDICT_INVALID"}


def test_v2_approved_verdict_passes():
    ok, detail, code = merge_pr.evaluate_attestation(
        [_v2("verdict: approved\n" + EVIDENCE_CONTENT)], 487, NOW_MS - 7200_000,
        run_json=evidence_run_json)
    assert ok, detail
    assert code is None


def test_v2_rejected_verdict_blocks():
    ok, _, code = merge_pr.evaluate_attestation(
        [_v2("verdict: rejected — misses the migration\n" + EVIDENCE_CONTENT)],
        487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_VERDICT_REJECTED"


def test_v2_unknown_verdict_is_invalid_not_missing():
    """The judgement happened, it just isn't a word the gate reads. Saying
    MISSING would send the tester to re-attest instead of routing the
    ambiguity to adjudication."""
    ok, detail, code = merge_pr.evaluate_attestation(
        [_v2("verdict: deferred-to-next-week\n" + EVIDENCE_CONTENT)],
        487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_VERDICT_INVALID"
    assert "deferred" in detail


def test_v2_hold_is_its_own_diagnosis():
    """`verdict: hold` exists in live data (acc7f963, #841): approval withheld,
    no defect asserted. Not a rejection (nothing to fix), not invalid."""
    ok, _, code = merge_pr.evaluate_attestation(
        [_v2("verdict: hold\n" + EVIDENCE_CONTENT)], 487, NOW_MS - 7200_000,
        run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_VERDICT_HOLD"


def test_v2_verdict_declared_only_in_tags_counts():
    """The tester convention puts the verdict in a tag (13 live rows carry
    verdict:approve). A v2 row declaring it there has declared it."""
    ok, detail, code = merge_pr.evaluate_attestation(
        [_v2(EVIDENCE_CONTENT, tags=["type:attestation", "pr:487",
                                     "status:done", "verdict:approve"])],
        487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok, detail


def test_v2_body_verdict_wins_over_tag():
    row = _v2("verdict: rejected — see note\n" + EVIDENCE_CONTENT,
              tags=["type:attestation", "pr:487", "verdict:approve"])
    ok, _, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_VERDICT_REJECTED"


def test_unknown_contract_fails_closed():
    """A v3 row must not be read under v2's looser rules."""
    ok, detail, code = merge_pr.evaluate_attestation(
        [rec(content="policy: attestation/v3\nverdict: approved\n"
                     + EVIDENCE_CONTENT)],
        487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_POLICY_UNSUPPORTED"


def test_v2_approval_without_cited_ci_still_fails_evidence_rule():
    """A verdict is required, not sufficient: the CI citation rule is
    unchanged beneath it."""
    row = _v2("verdict: approved\nEngine reports 54/54 passing.")
    row["title"] = "Attestation for PR #487"  # no run id anywhere in the row
    ok, _, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_NO_CI_EVIDENCE"


# ── gate 3: the row must cover the head it claims to have read ────────

def rollup(n):
    """A head's check-rollup of n completed, passing checks."""
    return [check(f"job-{i}") for i in range(n)]


def test_extract_check_count_matches_every_emitted_phrasing():
    """The card's phrasing, the vendor path's parenthetical, and the
    check-runs vocabulary all count as stating the rollup."""
    assert merge_pr.extract_check_count(
        "Rollup at 1b582724b: 76 checks, all success") == 76
    assert merge_pr.extract_check_count(
        "- every check at this head completed successfully (76 checks)") == 76
    assert merge_pr.extract_check_count("all 76 check-runs green") == 76
    # A bare number is not a claim about the rollup.
    assert merge_pr.extract_check_count("Engine reports 54/54 passing") is None
    assert merge_pr.extract_check_count("CI run 36000000001: success") is None


def test_v2_stated_rollup_matching_the_head_passes():
    ok, detail, code = merge_pr.evaluate_attestation(
        [_v2("verdict: approved\nRollup at a8b1dfc6: 3 checks, all success\n"
             + EVIDENCE_CONTENT)],
        487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state={"statusCheckRollup": rollup(3)})
    assert ok, detail
    assert "3 checks stated and matched" in detail


def test_v2_stated_rollup_that_does_not_match_fails_coverage():
    """The row read something other than the whole head. Both figures are in
    the detail so the tester sees which side is stale."""
    ok, detail, code = merge_pr.evaluate_attestation(
        [_v2("verdict: approved\nRollup at a8b1dfc6: 30 checks, all success\n"
             + EVIDENCE_CONTENT)],
        487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state={"statusCheckRollup": rollup(76)})
    assert not ok
    assert code == "ATT_CI_COVERAGE"
    assert "states 30 checks" in detail and "has 76" in detail


def test_v2_single_green_run_at_a_76_check_head_fails_coverage():
    """THE test for this change — the #865 near-miss, replayed.

    A v2 approval citing one verified green run against a 76-check head, with
    no rollup figure. Every check that existed before this rule passes here:
    shape, freshness, verdict, cited-run verification. Only coverage refuses
    it, which is the point: a mechanical signal (one green run) is not
    evidence that the tester read the head."""
    row = _v2("verdict: approved\n" + EVIDENCE_CONTENT)
    ok, detail, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json,
        head_sha="a8b1dfc600000000000000000000000000000000",
        pr_state={"statusCheckRollup": rollup(76)})
    assert not ok
    assert code == "ATT_CI_COVERAGE"
    assert "states no rollup count" in detail
    # and not one of the neighbouring diagnoses
    assert code not in {"ATT_NO_CI_EVIDENCE", "ATT_VERDICT_MISSING",
                        "ATT_STALE_HEAD", "ATT_CI_LOOKUP_FAILED"}


def test_legacy_row_without_a_rollup_figure_keeps_its_reading():
    """No declared contract, no new requirement: rows written before v2 are
    not retroactively failed for a line they were never asked for."""
    legacy = rec(rec_id="94e304ed", title="Attestation for PR #487",
                 content="CI run 36000000001: CI checks verified success; "
                         "head SHA verified for PR #487")
    ok, detail, code = merge_pr.evaluate_attestation(
        [legacy], 487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state={"statusCheckRollup": rollup(76)})
    assert ok, detail
    assert code is None


def test_coverage_is_skipped_without_a_rollup_to_compare_against():
    """An empty/absent rollup is gate 2's CI_NO_CHECKS diagnosis. Gate 3 must
    not report the same absence under a second name, and the callers that
    evaluate attestations without PR state keep working unchanged."""
    for pr_state in (None, {}, {"statusCheckRollup": []}):
        ok, detail, code = merge_pr.evaluate_attestation(
            [_v2("verdict: approved\n" + EVIDENCE_CONTENT)],
            487, NOW_MS - 7200_000, run_json=evidence_run_json,
            pr_state=pr_state)
        assert ok, (pr_state, detail)


# ── gate 3: vendor automation is a different authority ───────────────────

def _vendor_pr(author="dependabot[bot]", title="Bump lodash from 4.17.20 to 4.17.21",
               body="update-type: version-update:semver-patch"):
    return {"author": {"login": author}, "title": title, "body": body}


VENDOR_FILES = ["typescript/package-lock.json"]


def test_rule_verdict_verified_passes():
    row = rec(
        rec_id="vend0001",
        tags=["type:attestation", "pr:487", "type:vendor-bump", "status:done"],
        content=("policy: attestation/v2\nverdict: approved_by_rule\n"
                 "vendor rule: vendor-bump/v1\n" + EVIDENCE_CONTENT),
    )
    ok, detail, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state=_vendor_pr(), files_getter=lambda n: VENDOR_FILES)
    assert ok, detail
    assert "vendor rule vendor-bump/v1 verified" in detail


def test_rule_verdict_on_a_code_pr_is_refused():
    """#860/#861 carry type:vendor-bump while touching bin/ and config/, so
    the tag alone must not buy vendor leniency. The live diff decides."""
    row = rec(
        rec_id="86000000",
        tags=["type:attestation", "pr:487", "type:vendor-bump"],
        content=("policy: attestation/v2\nverdict: approved_by_rule\n"
                 "vendor rule: vendor-bump/v1\n" + EVIDENCE_CONTENT),
    )
    ok, detail, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state=_vendor_pr(author="mapippins"),
        files_getter=lambda n: ["bin/merge_pr.py"])
    assert not ok
    assert code == "ATT_VENDOR_RULE_UNVERIFIED"


def test_rule_verdict_without_vendor_tag_is_refused():
    row = rec(content=("policy: attestation/v2\nverdict: approved_by_rule\n"
                       "vendor rule: vendor-bump/v1\n" + EVIDENCE_CONTENT))
    ok, _, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state=_vendor_pr(), files_getter=lambda n: VENDOR_FILES)
    assert not ok
    assert code == "ATT_VENDOR_RULE_UNVERIFIED"


def test_rule_verdict_must_record_the_rule():
    """An approval by rule must be reproducible, not a magic string."""
    row = rec(tags=["type:attestation", "pr:487", "type:vendor-bump"],
              content="policy: attestation/v2\nverdict: approved_by_rule\n"
                      + EVIDENCE_CONTENT)
    ok, detail, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state=_vendor_pr(), files_getter=lambda n: VENDOR_FILES)
    assert not ok
    assert code == "ATT_VENDOR_RULE_UNVERIFIED"
    assert "rule that authorized it" in detail


def test_rule_verdict_refuses_semver_major():
    row = rec(tags=["type:attestation", "pr:487", "type:vendor-bump"],
              content=("policy: attestation/v2\nverdict: approved_by_rule\n"
                       "vendor rule: vendor-bump/v1\n" + EVIDENCE_CONTENT))
    ok, _, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state=_vendor_pr(title="Bump lodash from 4.17.20 to 5.0.0",
                            body="update-type: version-update:semver-major"),
        files_getter=lambda n: VENDOR_FILES)
    assert not ok
    assert code == "ATT_VENDOR_RULE_UNVERIFIED"


def test_rule_verdict_without_diff_context_fails_closed():
    row = rec(tags=["type:attestation", "pr:487", "type:vendor-bump"],
              content=("policy: attestation/v2\nverdict: approved_by_rule\n"
                       "vendor rule: vendor-bump/v1\n" + EVIDENCE_CONTENT))
    ok, _, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == "ATT_VENDOR_RULE_UNVERIFIED"


def test_prose_mention_of_rejection_does_not_trip_the_gate():
    """A false rejection blocks a good PR as wrongly as a missed one merges a
    bad one, so only a DECLARED verdict counts."""
    passing = rec(
        content="No rejection is warranted; siblings are untouched.\n" + EVIDENCE_CONTENT,
    )
    ok, detail, code = merge_pr.evaluate_attestation(
        [passing], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok


def test_newest_verdict_wins_over_older_rejection():
    """A rejection followed by a fresh approval after the fix is the normal
    unblock path and must pass."""
    head_ms = NOW_MS - 7200_000
    records = [
        rec(rec_id="rej1", created_ms=NOW_MS - 5400_000,
            content="Verdict: REJECTED\n" + EVIDENCE_CONTENT),
        rec(rec_id="app1", created_ms=NOW_MS - 3600_000,
            content="Verdict: APPROVED\n" + EVIDENCE_CONTENT),
    ]
    ok, detail, code = merge_pr.evaluate_attestation(
        records, 487, head_ms, run_json=evidence_run_json)
    assert ok
    assert "app1" in detail


def test_attestation_verdict_parses_real_row_shape():
    assert merge_pr.attestation_verdict(
        {"content": "TESTER VERDICT: REJECTED — reason"}) == "rejected"
    assert merge_pr.attestation_verdict(
        {"content": "**Verdict:** APPROVED"}) == "approved"
    assert merge_pr.attestation_verdict({"content": "no verdict here"}) is None


def test_attestation_verdict_reads_a_space_separated_row():
    """Record bcaf01ad (#823) ends "... unverified. Verdict REJECTED." with no
    colon. Reading that as "no verdict" downgraded a refusal into a
    re-attestation request, so the space form is read for recognized words
    only (prose still cannot trip it)."""
    assert merge_pr.attestation_verdict(
        {"content": "Pillow major bump safety unverified. Verdict REJECTED."
         }) == "rejected"
    assert merge_pr.attestation_verdict(
        {"content": "The verdict took a week to arrive."}) is None


def test_prose_after_the_declaration_cannot_shadow_it():
    """Row f2949cbf (#872) declared `Verdict: approved.` and was then refused
    ATT_VERDICT_INVALID because a later sentence said the code no longer reads
    "the run verdict: classifyLadder". The label plus any following word was
    read as the row's declaration, so a recognized approval lost to prose about
    the code being reviewed. The same thing happened again to the row attesting
    the fix itself (#873), which is what makes it a parser defect rather than
    one careless author."""
    body = (
        "Verdict: approved.\n\n"
        "I confirmed nothing still reads the run verdict: classifyLadder's\n"
        "signature takes only AttemptOutcome[].\n"
    )
    assert merge_pr.attestation_verdict({"content": body}) == "approved"
    # The last RECOGNIZED declaration still wins over an earlier one.
    assert merge_pr.attestation_verdict(
        {"content": "Quoted: Verdict: rejected. Mine: verdict: approved."}
    ) == "approved"


def test_an_unrecognized_token_alone_is_still_declared_not_absent():
    """Falling back to the tag when the only declaration is unreadable would
    turn a typo into a silent approval (or a silent pass-through to the legacy
    checks). INVALID must stay distinguishable from MISSING."""
    assert merge_pr.attestation_verdict(
        {"content": "verdict: approvedd"}) == "approvedd"
    assert merge_pr.attestation_verdict(
        {"content": "verdict: classifyLadder"}) == "classifyladder"


def test_rule_verdict_with_spaces_is_not_a_plain_approval():
    """`approved by rule` must not slip through as an ordinary approval just
    because it was written without an underscore."""
    row = rec(tags=["type:attestation", "pr:487"],
              content="policy: attestation/v2\nverdict: approved by rule\n"
                      + EVIDENCE_CONTENT)
    ok, _, code = merge_pr.evaluate_attestation(
        [row], 487, NOW_MS - 7200_000, run_json=evidence_run_json,
        pr_state=_vendor_pr(), files_getter=lambda n: VENDOR_FILES)
    assert not ok
    assert code == "ATT_VENDOR_RULE_UNVERIFIED"


# ── gate 3: withdrawal (Decision 24) beats the shape test ────────────────

def test_empty_indexed_lookup_falls_back_to_the_scan():
    """Measured regression (2026-11-03): /api/attestations?pr=842 returned
    items:[] for a PR whose real attestation was in the table, so gate 3 said
    ATT_MISSING. An empty indexed result must not be read as absence."""
    def http_get(url):
        if "/api/attestations" in url:
            return {"items": [], "total": 0, "pr": 487}
        if "/api/agent-records" in url:
            return {"items": [rec(tags=["type:attestation", "gate:487",
                                        "verdict:approve"])]}
        raise AssertionError(f"unexpected url {url}")

    ok, detail, code = merge_pr.attestation_check(
        http_get, 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok, detail
    assert "scan fallback" in detail
    assert "inconclusive" in detail


def test_populated_indexed_lookup_does_not_scan():
    """The fallback must not turn the fast path into a scan: a populated
    indexed result is authoritative."""
    def http_get(url):
        if "/api/attestations" in url:
            return {"items": [rec()]}
        if "/api/agent-records" in url:
            raise AssertionError("scan should not run when the index has rows")
        raise AssertionError(f"unexpected url {url}")

    ok, detail, code = merge_pr.attestation_check(
        http_get, 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok, detail
    assert "indexed lookup" in detail


def test_retired_legacy_attestation_is_not_an_attestation():
    """Retirement drops status:done and adds status:retired, keeping
    type:attestation and pr:487. The row is still attestation-SHAPED, so
    without the withdrawal filter gate 3 reports ATT_NO_CI_EVIDENCE forever
    and no retired attestation can ever be cleared."""
    retired = rec(
        recordType="report",
        tags=["type:attestation", "pr:487", "status:retired"],
        title="[RETIRED 2026-11-03] Vendor attestation - PR #487",
        content="",
    )
    ok, detail, code = merge_pr.evaluate_attestation(
        [retired], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == merge_pr.gate_codes.ATT_MISSING, (
        f"withdrawn rows must fall back to the routine-silent ATT_MISSING, "
        f"got {code}: {detail}"
    )


def test_superseded_canonical_attestation_is_not_an_attestation():
    """Same for supersession: type:approval survives, status:done does not."""
    superseded = rec(tags=["type:approval", "pr:487", "status:superseded",
                           "superseded-by:deadbeef"])
    ok, detail, code = merge_pr.evaluate_attestation(
        [superseded], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok
    assert code == merge_pr.gate_codes.ATT_MISSING


def test_withdrawn_row_does_not_count_as_a_mention_either():
    """A withdrawn row must not survive as a *mention*: that path returns
    ATT_SHAPE_UNSEEN, which is just as noisy as ATT_NO_CI_EVIDENCE and would
    keep the queue nagging about a record nobody can act on."""
    retired = rec(tags=["type:attestation", "pr:487", "status:retired"])
    ok, detail, code = merge_pr.evaluate_attestation(
        [retired], 487, NOW_MS - 7200_000)
    assert not ok
    assert "mention" not in detail
    assert code == merge_pr.gate_codes.ATT_MISSING


def test_live_attestation_still_passes_alongside_a_withdrawn_one():
    """Withdrawal must remove only the withdrawn row: a fresh live
    attestation in the same set still satisfies the gate."""
    retired = rec(
        rec_id="dead1111",
        tags=["type:attestation", "pr:487", "status:retired"],
        title="[RETIRED 2026-11-03] Vendor attestation - PR #487",
        content="",
    )
    live = rec(rec_id="beef2222")
    ok, detail, code = merge_pr.evaluate_attestation(
        [retired, live], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok, detail
    assert "CI run(s) verified" in detail


def test_is_withdrawn_matches_only_withdrawal_statuses():
    assert merge_pr.is_withdrawn({"tags": ["status:retired", "pr:1"]})
    assert merge_pr.is_withdrawn({"tags": ["status:superseded"]})
    assert not merge_pr.is_withdrawn({"tags": ["status:done", "type:attestation"]})
    assert not merge_pr.is_withdrawn({"tags": ["status:open"]})
    assert not merge_pr.is_withdrawn({})


def test_fresh_attestation_passes():
    head_ms = NOW_MS - 7200_000  # head committed 2h ago
    records = [rec(created_ms=NOW_MS - 3600_000)]  # attested 1h ago
    ok, detail, code = merge_pr.evaluate_attestation(
        records, 487, head_ms, run_json=evidence_run_json)
    assert ok
    assert "postdates" in detail


def test_attestation_older_than_head_fails():
    head_ms = NOW_MS - 600_000  # head committed 10 min ago
    records = [rec(created_ms=NOW_MS - 3600_000)]  # attested 1h ago
    ok, detail, code = merge_pr.evaluate_attestation(records, 487, head_ms)
    assert not ok
    assert "predates head commit" in detail


def test_unknown_head_date_fails_closed():
    records = [rec()]
    ok, detail, code = merge_pr.evaluate_attestation(records, 487, None)
    assert not ok
    assert "unknown" in detail


def test_newest_of_multiple_is_used():
    head_ms = NOW_MS - 7200_000
    records = [
        rec(rec_id="old1", created_ms=NOW_MS - 86_400_000),   # old attestation
        rec(rec_id="new1", created_ms=NOW_MS - 3600_000),     # fresh attestation
    ]
    ok, detail, code = merge_pr.evaluate_attestation(
        records, 487, head_ms, run_json=evidence_run_json)
    assert ok
    assert "new1" in detail


# ── parse_iso_to_ms ──────────────────────────────────────────────────────

def test_parse_iso_z():
    assert merge_pr.parse_iso_to_ms("2026-09-23T16:02:10Z") > 1_700_000_000_000


def test_parse_iso_naive_treated_as_utc():
    assert (merge_pr.parse_iso_to_ms("2026-09-23T16:02:10")
            == merge_pr.parse_iso_to_ms("2026-09-23T16:02:10Z"))


# ── fetch_head_commit_date_ms (both gh/GraphQL and REST shapes) ─────────

def test_head_date_graphql_flat_shape():
    def run_json(*_a):
        return {"commits": [{"committedDate": "2026-09-23T15:57:19Z", "oid": "abc"}]}

    assert merge_pr.fetch_head_commit_date_ms(491, run_json) is not None


def test_head_date_rest_nested_shape():
    def run_json(*_a):
        return {"commits": [{"commit": {"committer": {"date": "2026-09-23T15:57:19Z"}}}]}

    assert merge_pr.fetch_head_commit_date_ms(491, run_json) is not None


def test_head_date_missing_fails_to_none():
    def run_json(*_a):
        return {"commits": [{"oid": "abc"}]}

    assert merge_pr.fetch_head_commit_date_ms(491, run_json) is None


# ── full evaluate() with fakes ───────────────────────────────────────────

def make_fakes(pr_overrides=None, rollup=None, records=None, head_date="2026-09-23T10:00:00Z"):
    pr = {
        "number": 487,
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": "a8b1dfc600000000000000000000000000000000",
        "headRefName": "feat/x",
        "baseRefName": "main",
        "title": "test(probe): regression tests",
        "statusCheckRollup": rollup if rollup is not None else [check("build")],
    }
    pr.update(pr_overrides or {})
    commits = {"commits": [{"committedDate": head_date, "oid": "abc"}]}

    def run_json(*args):
        args = tuple(str(a) for a in args)
        if "commits" in args:
            return commits
        if any("actions/runs/" in a for a in args):
            return evidence_run_json(*args)
        return pr

    def http_get(url):
        return {"items": records if records is not None else []}

    return run_json, http_get


def test_evaluate_all_gates_pass():
    run_json, http_get = make_fakes(records=[rec(created_ms=NOW_MS - 3600_000)])
    gates, _pr = merge_pr.evaluate(487, run_json=run_json, http_get=http_get, env={})
    assert [g.name for g in gates] == [
        "pr open & ready", "ci green", "tester attestation", "head adds changes"]
    assert all(g.passed for g in gates)


def test_evaluate_draft_blocks_gate1():
    run_json, http_get = make_fakes(pr_overrides={"isDraft": True})
    gates, _ = merge_pr.evaluate(487, run_json=run_json, http_get=http_get, env={})
    assert not gates[0].passed


# ── head adds changes (the empty-PR gate) ───────────────────────────────

HEAD_SHA = "e33a67a9" + "0" * 32


def make_git(files=("a.py",), ancestor=False, fetch_rc=0, head_present=True,
             cherry=None, cherry_rc=0):
    """Fake git: the calls changes_report() makes, and nothing else."""
    def git(*args):
        a = tuple(str(x) for x in args)
        if a[0] == "fetch":
            return (fetch_rc, "" if fetch_rc == 0 else "network down")
        if a[:2] == ("rev-parse", "--verify"):
            return (0 if head_present else 1, "")
        if a[0] == "merge-base":
            return (0 if ancestor else 1, "")
        if a[0] == "cherry":
            lines = ["+1111111 new commit"] if cherry is None else cherry
            return (cherry_rc, "\n".join(lines))
        if a[:2] == ("diff", "--name-only"):
            return (0, "\n".join(files))
        return (1, f"unexpected git call {a}")
    return git


def _pr(head=HEAD_SHA, base="main"):
    return {"headRefOid": head, "baseRefName": base}


@pytest.fixture(autouse=True)
def _neutral_git(monkeypatch):
    """Every evaluate() test sees a head that does add a change."""
    monkeypatch.setattr(merge_pr, "_git", make_git())


def test_changes_report_passes_when_a_commit_is_new():
    ok, detail, code = merge_pr.changes_report(_pr(), git=make_git(("a.py", "b.py")))
    assert ok and code is None
    assert "adds 1 commit(s) touching 2 file(s) against main" in detail


def test_changes_report_refuses_a_head_already_in_the_base():
    # PR #1205: the head was an already-merged commit. GitHub still reports
    # changedFiles=2 for it, so only ancestry against the live base can see it.
    ok, detail, code = merge_pr.changes_report(_pr(), git=make_git(ancestor=True))
    assert not ok
    assert code == "PR_NO_CHANGES"
    assert "already in main" in detail and "nothing to merge" in detail


def test_changes_report_refuses_a_patch_equivalent_head():
    # The #1205 shape exactly: one commit, already upstream as a squash.
    ok, detail, code = merge_pr.changes_report(
        _pr(), git=make_git(cherry=["- e33a67a9 test: fix the drift fix line"]))
    assert not ok and code == "PR_NO_CHANGES"
    assert "patch-equivalent" in detail and "nothing to merge" in detail


def test_changes_report_fails_closed_when_cherry_fails():
    ok, _detail, code = merge_pr.changes_report(_pr(), git=make_git(cherry_rc=128))
    assert not ok and code == "PR_CHANGES_UNKNOWN"


def test_changes_report_fails_closed_when_the_base_cannot_be_fetched():
    ok, detail, code = merge_pr.changes_report(_pr(), git=make_git(fetch_rc=128))
    assert not ok and code == "PR_CHANGES_UNKNOWN"
    assert "fail closed" in detail and "could not fetch main" in detail


def test_changes_report_fails_closed_when_the_head_is_unknown():
    git = make_git(head_present=False, fetch_rc=128)
    ok, _detail, code = merge_pr.changes_report(_pr(), git=git)
    assert not ok and code == "PR_CHANGES_UNKNOWN"


def test_changes_report_fails_closed_without_a_head_sha():
    ok, _detail, code = merge_pr.changes_report(_pr(head=""), git=make_git())
    assert not ok and code == "PR_CHANGES_UNKNOWN"


def test_evaluate_refuses_a_pr_that_adds_nothing():
    run_json, http_get = make_fakes(records=[rec(created_ms=NOW_MS - 3600_000)])
    gates, _ = merge_pr.evaluate(487, run_json=run_json, http_get=http_get, env={},
                                 git=make_git(ancestor=True))
    last = gates[-1]
    assert last.name == "head adds changes"
    assert not last.passed
    assert last.code == "PR_NO_CHANGES"
    assert not all(g.passed or g.bypassed for g in gates), "the run must not be mergeable"


def test_evaluate_empty_head_gate_is_not_bypassable():
    run_json, http_get = make_fakes()
    gates, _ = merge_pr.evaluate(
        487, run_json=run_json, http_get=http_get, env={merge_pr.BYPASS_ENV: "1"},
        git=make_git(ancestor=True))
    assert not gates[-1].passed, "the operator bypass is for attestation only"


def test_empty_pr_codes_are_known():
    gc = merge_pr.gate_codes
    assert gc.PR_NO_CHANGES in gc.ALL_CODES
    assert gc.PR_CHANGES_UNKNOWN in gc.ALL_CODES
    assert gc.extract_codes("[FAIL] head adds changes (PR_NO_CHANGES): x") == ["PR_NO_CHANGES"]


def test_evaluate_missing_attestation_blocks_gate3():
    run_json, http_get = make_fakes(records=[])
    gates, _ = merge_pr.evaluate(487, run_json=run_json, http_get=http_get, env={})
    assert not gates[2].passed
    assert not gates[2].bypassed


def test_evaluate_bypass_flips_gate3_only_when_failing():
    run_json, http_get = make_fakes(records=[])
    gates, _ = merge_pr.evaluate(
        487, run_json=run_json, http_get=http_get, env={merge_pr.BYPASS_ENV: "1"}
    )
    gate3 = gates[2]
    assert gate3.passed and gate3.bypassed and "BYPASSED" in gate3.name
    # gates 1 and 2 untouched by the bypass
    assert gates[0].passed and gates[1].passed


def test_evaluate_bypass_does_not_mask_already_passing_gate():
    run_json, http_get = make_fakes(records=[rec(created_ms=NOW_MS - 3600_000)])
    gates, _ = merge_pr.evaluate(
        487, run_json=run_json, http_get=http_get, env={merge_pr.BYPASS_ENV: "1"}
    )
    gate3 = gates[2]
    assert gate3.passed and not gate3.bypassed  # normal PASS, no bypass label


def test_evaluate_attestation_lookup_failure_fails_closed():
    def boom_http_get(url):
        raise RuntimeError("nebula down")

    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(487, run_json=run_json, http_get=boom_http_get, env={})
    gate3 = gates[2]
    assert not gate3.passed
    assert "fail closed" in gate3.detail


# ── gate 3c: indexed /api/attestations lookup + scan fallback ────────────

def _dispatching_http(attestations, mentions, scan):
    """Fake nebula: dispatch by URL path so the indexed endpoint, the
    pr-tag mention lookup, and the legacy scan serve different data."""
    def http_get(url):
        if "/api/attestations?" in url:
            return {"items": attestations, "total": len(attestations)}
        if "role=tester" in url and "tag=pr:" in url:
            return {"items": mentions}
        if "/api/agent-records" in url:
            return {"items": scan}
        raise RuntimeError(f"unexpected url {url}")
    return http_get


def test_indexed_lookup_is_exact_and_preferred_over_scan():
    """The scan path contains only a poison intent row; the indexed endpoint
    returns the canonical attestation. Gate must pass via the indexed row —
    proving exact lookup, not a newest-N scan over mixed data."""
    poison = rec(
        rec_id="b8acd611", recordType="engineering_log",
        tags=["to:engineer", "type:status-update", "pr:487"],
        title="Tester intent: attest PR #487",
    )
    canonical = rec(created_ms=NOW_MS - 3600_000)
    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(
        487, run_json=run_json,
        http_get=_dispatching_http([canonical], [poison], [poison]), env={})
    gate3 = gates[2]
    assert gate3.passed
    assert "indexed lookup" in gate3.detail


def test_fallback_to_scan_when_attestations_endpoint_unavailable():
    """Old server (endpoint raises): fall back to the bounded scan —
    fail-safe, never fail-open."""
    def http_get(url):
        if "/api/attestations?" in url:
            raise RuntimeError("404: unknown route")
        return {"items": [rec(created_ms=NOW_MS - 3600_000)]}

    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(487, run_json=run_json, http_get=http_get, env={})
    gate3 = gates[2]
    assert gate3.passed
    assert "scan fallback" in gate3.detail


def test_fallback_scan_still_fails_closed_on_empty():
    def http_get(url):
        if "/api/attestations?" in url:
            raise RuntimeError("404: unknown route")
        return {"items": []}

    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(487, run_json=run_json, http_get=http_get, env={})
    assert not gates[2].passed


def test_indexed_empty_refusal_names_markerless_mentions():
    """Indexed empty result + marker-less tester mentions: refusal explains
    the gap by name (the 84ca2388 remediation UX).

    An empty indexed result now falls through to the bounded scan rather than
    ending the lookup, so the provenance note reads "scan fallback …
    inconclusive" instead of "(indexed lookup)". The contract this test
    guards — that the refusal NAMES the marker-less mentions instead of just
    saying "missing" — is unchanged and still asserted below."""
    poison = rec(
        rec_id="b8acd611", recordType="engineering_log",
        tags=["to:engineer", "type:status-update", "pr:492"],
        title="Tester intent: attest PR #492",
    )
    finding = rec(
        rec_id="84ca2388", recordType="inspection",
        tags=["to:engineer", "type:rejection", "pr:492"],
        title="Tester finding: gate accepts non-attestation records",
    )
    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(
        492, run_json=run_json,
        http_get=_dispatching_http([], [poison, finding], [poison, finding]), env={})
    gate3 = gates[2]
    assert not gate3.passed
    assert "scan fallback" in gate3.detail and "inconclusive" in gate3.detail
    assert "b8acd611" in gate3.detail and "84ca2388" in gate3.detail
    assert "attestation marker" in gate3.detail


def test_fetch_attestations_never_raises_and_shape_checks():
    assert merge_pr.fetch_attestations(lambda url: (_ for _ in ()).throw(RuntimeError("x")), 492) is None
    assert merge_pr.fetch_attestations(lambda url: {"items": "not-a-list"}, 492) is None
    assert merge_pr.fetch_attestations(lambda url: ["legacy-list-shape"], 492) is None
    assert merge_pr.fetch_attestations(lambda url: {"items": [{"id": "x"}]}, 492) == [{"id": "x"}]



def test_evaluate_gh_failure_yields_single_fail_closed_gate():
    """gh unavailable (e.g. outside a repo): clean refusal, no traceback."""
    def boom(*args):
        raise subprocess.CalledProcessError(
            1, ["gh", "pr", "view"], stderr="not a git repository (or any parent)"
        )

    gates, pr = merge_pr.evaluate(491, run_json=boom, http_get=lambda url: {}, env={})
    assert len(gates) == 1
    assert gates[0].name == "github pr lookup"
    assert not gates[0].passed
    assert "gh lookup failed" in gates[0].detail
    assert "fail closed" in gates[0].detail
    assert pr == {}


def test_format_report_marks_and_verdict():
    gates = [
        merge_pr.GateResult("pr open & ready", True, "ok"),
        merge_pr.GateResult("ci green", False, "1 failed check"),
        merge_pr.GateResult("tester attestation (BYPASSED)", True, "bypassed", bypassed=True),
    ]
    report = merge_pr.format_report(487, gates)
    assert "[PASS] pr open & ready" in report
    assert "[FAIL] ci green" in report
    assert "[BYPASS] tester attestation" in report
    assert "GATE FAILURE" in report


# ── structured gate-failure codes (spec 86017db0) ────────────────────────

def test_checks_report_codes():
    assert merge_pr.checks_report([])[2] == "CI_NO_CHECKS"
    assert merge_pr.checks_report([check("build"), check("lint", status="IN_PROGRESS")])[2] == "CI_PENDING"
    assert merge_pr.checks_report([check("build"), check("lint", conclusion="FAILURE")])[2] == "CI_FAIL"
    assert merge_pr.checks_report([check("build")])[2] is None


def test_attestation_codes_missing_vs_shape_unseen():
    assert merge_pr.evaluate_attestation([], 487, NOW_MS)[2] == "ATT_MISSING"
    # tester record that MENTIONS the PR but carries no attestation marker
    mention_only = rec(rec_id="bbbb2222", tags=["pr:487"], recordType="report")
    ok, detail, code = merge_pr.evaluate_attestation([mention_only], 487, NOW_MS)
    assert not ok and code == "ATT_SHAPE_UNSEEN"


def test_attestation_codes_freshness():
    stale = rec(created_ms=NOW_MS - 7200_000)
    assert merge_pr.evaluate_attestation([stale], 487, NOW_MS)[2] == "ATT_STALE_HEAD"
    assert merge_pr.evaluate_attestation([rec()], 487, None)[2] == "HEAD_DATE_UNKNOWN"
    assert merge_pr.evaluate_attestation(
        [rec()], 487, NOW_MS - 7200_000, run_json=evidence_run_json)[2] is None


def test_pr_ready_codes_deterministic_order():
    assert merge_pr.pr_ready_code({"state": "MERGED", "isDraft": False, "mergeable": "MERGEABLE"}) == "PR_NOT_OPEN"
    assert merge_pr.pr_ready_code({"state": "OPEN", "isDraft": True, "mergeable": "MERGEABLE"}) == "PR_DRAFT"
    assert merge_pr.pr_ready_code({"state": "OPEN", "isDraft": False, "mergeable": "CONFLICTING"}) == "MERGE_CONFLICT"
    assert merge_pr.pr_ready_code({"state": "OPEN", "isDraft": False, "mergeable": None}) == "MERGE_UNKNOWN"


def test_format_report_includes_codes():
    gates = [
        merge_pr.GateResult("pr open & ready", True, "ok"),
        merge_pr.GateResult("tester attestation", False, "predates head", code="ATT_STALE_HEAD"),
    ]
    report = merge_pr.format_report(487, gates)
    assert "[FAIL] tester attestation (ATT_STALE_HEAD): predates head" in report
    assert "[PASS] pr open & ready: ok" in report, "no code => no parens (additive)"


def test_gates_to_json_shape():
    gates = [
        merge_pr.GateResult("pr open & ready", False, "conflicting", code="MERGE_CONFLICT"),
        merge_pr.GateResult("ci green", True, "all green"),
    ]
    doc = merge_pr.gates_to_json(487, gates, {"headRefOid": "abc123"})
    assert doc["pr"] == 487 and doc["head"] == "abc123" and doc["ok"] is False
    assert doc["gates"][0] == {"name": "pr open & ready", "passed": False,
                              "bypassed": False, "code": "MERGE_CONFLICT",
                              "detail": "conflicting"}
    assert doc["gates"][1]["code"] is None


def test_extract_codes_ordered_unique_and_strict():
    gc = merge_pr.gate_codes
    text = ("  [FAIL] ci green (CI_FAIL): 2 failed\n"
            "  [FAIL] tester attestation (ATT_STALE_HEAD): predates\n"
            "  [BYPASS] tester attestation (BYPASSED) (ATT_BYPASSED): op\n")
    assert gc.extract_codes(text) == ["CI_FAIL", "ATT_STALE_HEAD", "ATT_BYPASSED"]
    assert gc.extract_codes("  [FAIL] tester attestation (BYPASSED): x") == []
    assert gc.extract_codes("no codes here") == []
    # every emitted vocabulary member round-trips
    for c in gc.ALL_CODES:
        assert gc.extract_codes(f"[FAIL] x ({c}): y") == [c]


# ── gate 3d: CI-evidence rule (run IDs + conclusions, not stated counts) ──

def test_extract_ci_run_ids_forms():
    text = ("CI run 36000000001: gate job OK. CI runs 36000000002, 36000000003 "
            "also green.")
    assert merge_pr.extract_ci_run_ids(text) == [
        "36000000001", "36000000002", "36000000003",
    ]
    # Strict grammar: a bare "run #N" (no CI prefix) is not an attested run
    # reference — avoids false positives like "rerun #123".
    assert merge_pr.extract_ci_run_ids("also green; run #36000000004 too.") == []
    assert merge_pr.extract_ci_run_ids("engine reports 54/54 tests pass") == []
    assert merge_pr.extract_ci_run_ids("") == []


def test_extract_head_shas():
    assert merge_pr.extract_head_shas("at head 09f1f6cd and head SHA 1a2b3c4d5e6f") == [
        "09f1f6cd", "1a2b3c4d5e6f",
    ]
    assert merge_pr.extract_head_shas("no sha here") == []


def test_evidence_run_lookup_failure_fails_closed():
    # The fixture raises RuntimeError (no 404/not-found markers) -> transient
    # channel: gate still fails, but the failure is RETRYABLE, not "no
    # evidence" (Decision 15 item D).
    ok, detail, transient, _wrong = merge_pr.verify_ci_runs(
        ["36000000999"], "a8b1dfc6", run_json=evidence_run_json)
    assert not ok and transient and "transient" in detail


def test_evidence_run_404_is_genuinely_absent():
    """A definitive 404 (run reference does not exist) is NOT transient:
    it routes to ATT_NO_CI_EVIDENCE so the tester re-attests with a real
    run reference. Requires BOTH '404' and 'not found' markers (gh stderr
    shape) so a rate-limit body mentioning a URL never reads as absence."""
    def not_found_run(*args):
        raise RuntimeError("gh: HTTP 404: Not Found")

    ok, detail, transient, _wrong = merge_pr.verify_ci_runs(
        ["36000000999"], "a8b1dfc6", run_json=not_found_run)
    assert not ok and not transient

    att = rec(title="Tester attestation: PR #487 — CI run 36000000999 success")
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=not_found_run)
    assert not ok and code == "ATT_NO_CI_EVIDENCE"
    assert "fail closed" in detail


def test_cited_job_id_is_wrong_kind_not_missing_evidence():
    """The #1145 shape: the row cites the number from a `/job/<id>` URL.

    The runs API 404s on a job id, and before this code the gate answered
    ATT_NO_CI_EVIDENCE — "cite a run" — which reads as "you cited nothing"
    and sends the tester looking for a run that will never appear under that
    number. The id names a real job, so say so: ATT_CI_WRONG_ID, with the run
    the job belongs to. Both detection paths are pinned here: the textual
    `/job/<id>` link, and the jobs-API probe when the row cites the number
    without its URL.
    """
    def job_id_lookup(*args):
        q = " ".join(str(a) for a in args if not str(a).startswith("--jq"))
        if "/actions/jobs/145863161637" in q:
            return {"name": "Analyze (javascript)", "run_id": 47580091406}
        raise RuntimeError("gh: HTTP 404: Not Found")

    ok, detail, transient, wrong_id = merge_pr.verify_ci_runs(
        ["145863161637"], "a52961f2", run_json=job_id_lookup)
    assert not ok and not transient and wrong_id
    assert "JOB id" in detail
    assert "47580091406" in detail  # the run the tester should cite instead

    head = "a52961f2eb28f93a44688bb03178976c183e0a51"
    rollup3 = [check(f"job-{i}") for i in range(3)]

    with_url = _v2(
        "verdict: approved\n"
        "https://github.com/markpippins/nexus/actions/runs/47580091406/job/145863161637\n"
        "CI run 145863161637: Analyze (javascript) success\n"
        "Rollup at a52961f2: 3 checks, all success",
        title="Tester attestation: PR #487")
    ok, detail, code = merge_pr.evaluate_attestation(
        [with_url], 487, NOW_MS - 7200_000, head_sha=head,
        run_json=job_id_lookup, pr_state={"statusCheckRollup": rollup3})
    assert not ok
    assert code == "ATT_CI_WRONG_ID"
    assert "JOB id" in detail
    assert "no evidence" not in detail.lower()

    without_url = _v2(
        "verdict: approved\n"
        "CI run 145863161637: Analyze (javascript) success\n"
        "Rollup at a52961f2: 3 checks, all success",
        title="Tester attestation: PR #487")
    ok, detail, code = merge_pr.evaluate_attestation(
        [without_url], 487, NOW_MS - 7200_000, head_sha=head,
        run_json=job_id_lookup, pr_state={"statusCheckRollup": rollup3})
    assert not ok
    assert code == "ATT_CI_WRONG_ID"
    assert "47580091406" in detail


def test_evidence_run_transient_lookup_routes_no_post():
    """[D] A transient gh failure (429/network) must NOT surface as
    ATT_NO_CI_EVIDENCE (janitor would nag the tester to re-attest on every
    GitHub blip); it routes ATT_CI_LOOKUP_FAILED — retryable, no posts."""
    def rate_limited_run(*args):
        raise RuntimeError("gh: API rate limit exceeded (HTTP 429)")

    ok, detail, transient, _wrong = merge_pr.verify_ci_runs(
        ["36000000001"], "a8b1dfc6", run_json=rate_limited_run)
    assert not ok and transient

    att = rec()
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=rate_limited_run)
    assert not ok and code == "ATT_CI_LOOKUP_FAILED"
    assert "transient" in detail


def test_stated_counts_only_fail_att_no_ci_evidence():
    """The exact regression this rule exists for: a well-formed tester row
    that only restates the engine's counts must NOT satisfy gate 3."""
    counts_only = rec(
        rec_id="counts1",
        title="Tester attestation: PR #487 — 54/54 tests pass, 0 failed, 0 skipped",
        content="Engine (opencode/big-pickle) reports 54/54. Attested.",
    )
    ok, detail, code = merge_pr.evaluate_attestation(
        [counts_only], 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert not ok and code == "ATT_NO_CI_EVIDENCE"
    assert "self-attestation" in detail


def test_run_conclusion_failure_rejects_attestation():
    def failing_run(*args):
        return {"c": "failure", "s": "a8b1dfc600000000000000000000000000000000"}

    att = rec()
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000, run_json=failing_run)
    assert not ok and code == "ATT_NO_CI_EVIDENCE"
    assert "not success" in detail


def test_run_conclusion_skipped_rejects_attestation():
    """[A] Path-filtered SKIPPED runs carry the PR head_sha and execute no
    tests — accepting them would half-reopen the stated-counts gap."""
    def skipped_run(*args):
        return {"c": "skipped", "s": "a8b1dfc600000000000000000000000000000000"}

    att = rec(title="Tester attestation: PR #487 — CI run 36000000001 skipped")
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=skipped_run)
    assert not ok and code == "ATT_NO_CI_EVIDENCE"
    assert "success-only" in detail


def test_run_conclusion_neutral_rejects_attestation():
    """[A] NEUTRAL proves no run — fail closed like any non-success."""
    def neutral_run(*args):
        return {"c": "neutral", "s": "a8b1dfc600000000000000000000000000000000"}

    att = rec(title="Tester attestation: PR #487 — CI run 36000000001 neutral")
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=neutral_run)
    assert not ok and code == "ATT_NO_CI_EVIDENCE"
    assert "success-only" in detail


def test_run_without_head_sha_rejected():
    """[B] A run that omits head_sha has no code binding; accepting it on
    conclusion alone is exactly the pass path the tightening removes."""
    def shaless_run(*args):
        return {"c": "success", "s": ""}

    att = rec(title="Tester attestation: PR #487 — CI run 36000000001 success")
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=shaless_run)
    assert not ok and code == "ATT_NO_CI_EVIDENCE"
    assert "head_sha" in detail and "fail closed" in detail


def test_run_at_wrong_head_rejected():
    def other_head_run(*args):
        return {"c": "success", "s": "deadbeef00000000000000000000000000000000"}

    att = rec(title="Tester attestation: PR #487 — CI run 36000000001 success")
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=other_head_run)
    assert not ok and code == "ATT_NO_CI_EVIDENCE"
    assert "not this PR's head" in detail


def test_run_at_matching_head_passes_with_sha_note():
    att = rec()
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=evidence_run_json)
    assert ok and code is None
    assert "head SHA verified" in detail


def _dispatching_http_projection(attestations, mentions, scan, deep=True):
    """Fake nebula where /api/attestations returns the PROJECTION shape
    (id/recordType/role/tags/createdAt — no content), as the real endpoint's
    SELECT list does. deep=False also refuses the per-id fetches so the
    bounded-scan fallback path is exercised."""
    def http_get(url):
        if "/api/attestations?" in url:
            proj = [{k: v for k, v in a.items() if k != "content"} for a in attestations]
            return {"items": proj, "total": len(proj)}
        if "role=tester" in url and "tag=pr:" in url:
            return {"items": mentions}
        if deep and url.startswith("http://localhost:3101/api/agent-records/") and url.count("/") == 4:
            rid = url.rsplit("/", 1)[1]
            for a in attestations + scan:
                if str(a.get("id")) == rid:
                    return a
            raise RuntimeError(f"no record {rid}")
        if "/api/agent-records" in url:
            return {"items": scan}
        raise RuntimeError(f"unexpected url {url}")
    return http_get


def test_projection_rows_hydrated_from_scan_for_evidence():
    """Indexed rows lack content; the gate hydrates them so the CI-evidence
    rule can read the cited run IDs (per-id fetch, scan fallback)."""
    canonical = rec(created_ms=NOW_MS - 3600_000)
    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(
        487, run_json=run_json,
        http_get=_dispatching_http_projection([canonical], [], [canonical]), env={})
    gate3 = gates[2]
    assert gate3.passed
    assert "CI run(s) verified" in gate3.detail


def test_projection_hydration_by_id_does_not_need_scan_window():
    """[E] Decision 15: an attestation OUTSIDE the bounded scan's newest-N
    window (scan returns an unrelated page) still hydrates via the targeted
    per-id fetch and passes — previously it failed closed with a spurious
    re-attest nudge once it slid past the window."""
    old_attestation = rec(rec_id="old0aaaa", created_ms=NOW_MS - 86400_000 * 3)
    unrelated_page = [rec(rec_id=f"fill{i:04d}", role="builder",
                          created_ms=NOW_MS - i * 1000) for i in range(5)]
    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(
        487, run_json=run_json,
        http_get=_dispatching_http_projection(
            [old_attestation], [], unrelated_page, deep=True), env={})
    gate3 = gates[2]
    assert gate3.passed, gate3.detail
    assert "CI run(s) verified" in gate3.detail


def test_projection_hydration_falls_back_to_scan_when_id_fetch_unavailable():
    """[E] Routers/servers without the per-id route keep working: the gate
    falls back to the bounded scan for any record the targeted fetch could
    not retrieve."""
    canonical = rec(created_ms=NOW_MS - 3600_000)
    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(
        487, run_json=run_json,
        http_get=_dispatching_http_projection(
            [canonical], [], [canonical], deep=False), env={})
    gate3 = gates[2]
    assert gate3.passed
    assert "CI run(s) verified" in gate3.detail


def test_malformed_head_tag_fails_on_shape_not_prefix_bind():
    """[C] Decision 15: a present-but-malformed head: tag must fail on SHAPE
    (ATT_SHAPE_UNSEEN -> adjudication), never silently prefix-bind — a 4-hex
    tag would bind at ~1/65536."""
    att = rec(tags=["type:approval", "status:done", "pr:487", "head:ab12"])
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7200_000,
        head_sha="ab12ef6000000000000000000000000000000000",
        run_json=evidence_run_json)
    assert not ok and code == "ATT_SHAPE_UNSEEN"
    assert "malformed" in detail and "mint-head" in detail


def test_head_tag_40hex_and_7hex_shapes_still_bind():
    """[C] boundary: the legal 7-40 hex range keeps binding; 6 hex is now
    malformed (previously it prefix-bound)."""
    ok, _, _ = merge_pr.evaluate_attestation(
        [rec(tags=["type:approval", "status:done", "pr:487",
                   "head:a8b1dfc600000000000000000000000000000000"])],
        487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=evidence_run_json)
    assert ok
    ok, _, _ = merge_pr.evaluate_attestation(
        [rec(tags=["type:approval", "status:done", "pr:487", "head:a8b1dfc"])],
        487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=evidence_run_json)
    assert ok
    ok, detail, code = merge_pr.evaluate_attestation(
        [rec(tags=["type:approval", "status:done", "pr:487", "head:a8b1df"])],
        487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=evidence_run_json)
    assert not ok and code == "ATT_SHAPE_UNSEEN"


def test_hydration_preserves_indexed_created_at_when_point_drops_it():
    """DBA 48ac13e2 regression: the point endpoint historically returned no
    camelCase createdAt, so #648's by-id hydration swapped a good timestamp
    for none and evaluate_attestation's `or 0` bound the row at epoch 0 ->
    permanent ATT_STALE_HEAD. The gate must re-attach the indexed row's
    createdAt after hydration."""
    att = rec(created_ms=NOW_MS - 3600_000)
    projection = {k: v for k, v in att.items() if k != "content"}
    point = {k: v for k, v in att.items() if k != "createdAt"}  # content, no createdAt

    def http_get(url):
        if "/api/attestations?" in url:
            return {"items": [projection], "total": 1}
        if url.startswith("http://localhost:3101/api/agent-records/") and url.count("/") == 4:
            return point
        raise RuntimeError(f"unexpected url {url}")

    run_json, _ = make_fakes()
    ok, detail, code = merge_pr.attestation_check(
        http_get, 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=run_json)
    assert ok and code is None, (detail, code)
    assert "1970" not in detail


def test_hydration_coerces_iso_created_at_from_point_payload():
    """If the point endpoint returns a snake_case created_at (ISO), the gate
    coerces it into the epoch-ms createdAt the freshness predicate reads —
    no epoch-0 binding either way."""
    from datetime import datetime, timezone as _tz
    att = rec(created_ms=NOW_MS - 3600_000)
    projection = {k: v for k, v in att.items() if k != "content"}
    iso = datetime.fromtimestamp(att["createdAt"] / 1000, tz=_tz.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    point = {k: v for k, v in att.items() if k not in ("createdAt", "content")}
    point["created_at"] = iso

    def http_get(url):
        if "/api/attestations?" in url:
            return {"items": [projection], "total": 1}
        if url.startswith("http://localhost:3101/api/agent-records/") and url.count("/") == 4:
            return point
        raise RuntimeError(f"unexpected url {url}")

    run_json, _ = make_fakes()
    ok, detail, code = merge_pr.attestation_check(
        http_get, 487, NOW_MS - 7200_000,
        head_sha="a8b1dfc600000000000000000000000000000000",
        run_json=run_json)
    assert ok and code is None, (detail, code)
    assert "1970" not in detail


def test_projection_without_hydration_fails_closed_not_open():
    """If the scan cannot provide content either, the evidence rule fails
    closed with a self-explaining detail — never a silent pass. The
    projection here strips BOTH content and the evidencing title (title and
    body are both scanned for run references by design)."""
    canonical = rec(created_ms=NOW_MS - 3600_000)

    def no_content_anywhere(url):
        if "/api/attestations?" in url:
            proj = {k: v for k, v in canonical.items() if k not in ("content", "title")}
            proj["title"] = "Tester attestation: PR #487"
            return {"items": [proj], "total": 1}
        if "/api/agent-records" in url:
            raise RuntimeError("nebula scan unavailable")
        raise RuntimeError(f"unexpected url {url}")

    run_json, _ = make_fakes()
    gates, _ = merge_pr.evaluate(
        487, run_json=run_json, http_get=no_content_anywhere, env={})
    gate3 = gates[2]
    assert not gate3.passed
    assert gate3.code == "ATT_NO_CI_EVIDENCE"
    assert "cites no CI run references" in gate3.detail


def test_new_code_in_all_codes_roundtrip():
    gc = merge_pr.gate_codes
    assert gc.ATT_NO_CI_EVIDENCE in gc.ALL_CODES
    assert gc.extract_codes(
        "[FAIL] tester attestation (ATT_NO_CI_EVIDENCE): cites no CI run") == [
        "ATT_NO_CI_EVIDENCE"]


# ── gate 3d: point-endpoint contract — the timestamp must survive ────────
#
# The two nebula read paths have different projections:
#   GET /api/attestations?pr=<N>   camelCase rows, NO content (indexed)
#   GET /api/agent-records/:id      full record; camelCase + epoch-ms
#                                  timestamps via camelCaseRow (routes.ts)
# gate 3 hydrates the content-less indexed rows by record id, REPLACING them
# with the point response. A point response that omits `createdAt` therefore
# silently re-ages a fresh attestation to epoch 0, and the freshness rule
# (created_ms >= head_date_ms) can never be satisfied again.
#
# That is not hypothetical: the point handler returned the raw pg row
# (snake_case created_at, no createdAt key) until the fix in
# typescript/nebula-srv/src/routes.ts, so every hydrated attestation bound at
# 1970-01-01T00:00:00Z and green PRs #642/#645 were refused indefinitely with
# ATT_STALE_HEAD. These tests pin the contract from the gate's side.


def _split_endpoint_http(indexed, point_rows):
    """Fake nebula with the real two-endpoint split: the indexed projection
    carries no content, the point endpoint carries the full row."""
    def http_get(url):
        if "/api/attestations?pr=" in url:
            return {"items": indexed, "total": len(indexed)}
        if "/api/agent-records/" in url:
            return point_rows[url.rsplit("/", 1)[-1]]
        if "/api/agent-records" in url:
            return {"items": []}
        raise RuntimeError(f"unexpected url {url}")
    return http_get


HEAD_SHA = "a8b1dfc600000000000000000000000000000000"
RID = "07b09151"  # the re-issued attestation held at epoch 0 in production


def _indexed_row(att_ms):
    """Indexed /api/attestations projection: camelCase, no content."""
    return {
        "id": RID, "role": "tester", "recordType": "assessment",
        "createdAt": att_ms, "tags": ["type:approval", "status:done",
                                      "pr:487", f"head:{HEAD_SHA[:7]}"],
        "title": "Tester attestation: PR #487", "content": "",
    }


def _point_row(att_ms):
    """GET /api/agent-records/:id as the server serializes it post-fix."""
    return {
        "id": RID, "role": "tester", "recordType": "assessment",
        "createdAt": att_ms, "tags": ["type:approval", "status:done",
                                      "pr:487", f"head:{HEAD_SHA[:7]}"],
        "title": EVIDENCE_TITLE, "content": EVIDENCE_CONTENT,
    }


def test_point_fetch_preserves_created_at_through_hydration():
    """Regression: hydrating an indexed row by id must not cost the
    attestation its timestamp. Attested 1h ago, head 2h ago → gate passes on
    the real timestamp, and never reports a 1970 binding."""
    att_ms, head_ms = NOW_MS - 3600_000, NOW_MS - 7200_000
    ok, detail, code = merge_pr.attestation_check(
        _split_endpoint_http([_indexed_row(att_ms)], {RID: _point_row(att_ms)}),
        487, head_ms, head_sha=HEAD_SHA, run_json=evidence_run_json)
    assert ok, f"gate 3 refused a valid, head-bound attestation: {detail}"
    assert "1970" not in detail
    assert code is None


def test_point_response_without_created_at_repaired_from_indexed():
    """The shipped defect, updated per this test's own instruction: the
    pre-fix point response carried snake_case `created_at` and no `createdAt`
    (and snake_case `record_type`). Hydration swapped that row in, freshness
    compared 0 against the head date, and every attestation was refused at
    1970 no matter how new it was — the anomaly that held #642/#645.

    Updated when the gate hardened its own timestamp handling (DBA analysis
    48ac13e2, fix A — merged as PR #654, df46b49e): the gate now repairs a
    missing createdAt from the indexed row's timestamp, so the exact payload
    that used to bind at epoch 0 now passes on the real timestamp. The
    server-side contract fix (this PR's routes.ts half) remains the primary
    repair; the gate-side repair is the defense-in-depth that makes a future
    server regression non-fatal.
    """
    att_ms, head_ms = NOW_MS - 3600_000, NOW_MS - 7200_000
    raw_row = _point_row(att_ms)
    del raw_row["createdAt"]          # what the raw-row serialization produced
    raw_row["created_at"] = "2026-09-29T03:35:12.000Z"
    raw_row["record_type"] = raw_row.pop("recordType")
    raw_row["tags"].append("type:attestation")  # legacy shape survives the swap
    ok, detail, code = merge_pr.attestation_check(
        _split_endpoint_http([_indexed_row(att_ms)], {RID: raw_row}),
        487, head_ms, head_sha=HEAD_SHA, run_json=evidence_run_json)
    assert ok, f"gate 3 should repair the timestamp from the indexed row: {detail}"
    assert code is None
    assert "1970" not in detail


def test_point_handler_serializes_with_camel_case_row():
    """Source-level guard for the server-side half of the contract.

    The two tests above only pin the gate's behavior for a given payload —
    no hermetic test can observe a running server, so a revert of the
    routes.ts fix would leave the suite green while production broke again.
    Assert instead that every registered GET /api/agent-records/:id handler
    serializes through camelCaseRow, the serializer the list route already
    uses (camelCase keys + epoch-ms timestamps). Both handlers are checked:
    the second is currently unreachable, but it is registered on the same
    path and would become live the moment the first is removed.
    """
    routes = (Path(__file__).resolve().parents[2]
              / "typescript" / "nebula-srv" / "src" / "routes.ts")
    src = routes.read_text(encoding="utf-8")
    marker = "router.get('/agent-records/:id'"
    chunks = src.split(marker)[1:]
    assert chunks, "no GET /api/agent-records/:id handler found in routes.ts"
    raw = [c for c in chunks if "camelCaseRow(" not in c.split("router.")[0]]
    assert not raw, (
        "GET /api/agent-records/:id must serialize via camelCaseRow (camelCase "
        "keys + epoch-ms createdAt); a raw res.json() row drops createdAt and "
        "makes gate 3's freshness check bind at epoch 0 (DBA analysis "
        "48ac13e2 — held PRs #642/#645)"
    )

# ── gate 3e: a missing/unusable createdAt fails closed with its own code ──
#
# DBA records 48ac13e2 / 2a51e900. The evaluator used to coerce a missing
# createdAt to 0, binding the row at epoch 0 and reporting ATT_STALE_HEAD —
# a verdict that tells the tester to RE-ATTEST for a condition that no
# re-attestation can fix, because the cause is a record-endpoint
# serialization regression. That misdiagnosis is what froze the merge queue.
# #654 repairs the timestamp inside the by-id hydration path; these tests pin
# the second, independent half: the evaluator itself must refuse to guess.


def test_missing_created_at_fails_closed_with_dedicated_code():
    att = rec()
    del att["createdAt"]
    ok, detail, code = merge_pr.evaluate_attestation([att], 487, NOW_MS - 7200_000)
    assert not ok
    assert code == "ATT_TIMESTAMP_MISSING", code
    # The whole point: never a freshness verdict built on a fabricated epoch.
    assert code != "ATT_STALE_HEAD"
    assert "1970" not in detail
    assert "re-attesting will not clear it" in detail


def test_null_created_at_is_missing_not_epoch():
    att = rec(created_ms=None)
    att["createdAt"] = None
    ok, _detail, code = merge_pr.evaluate_attestation([att], 487, NOW_MS - 7200_000)
    assert not ok
    assert code == "ATT_TIMESTAMP_MISSING", code


def test_unparseable_created_at_fails_closed():
    att = rec()
    att["createdAt"] = "not-a-timestamp"
    ok, detail, code = merge_pr.evaluate_attestation([att], 487, NOW_MS - 7200_000)
    assert not ok
    assert code == "ATT_TIMESTAMP_MISSING", code
    assert "1970" not in detail


def test_boolean_created_at_is_type_confusion_not_epoch():
    """True is truthy, so the old `or 0` would have compared against 1 ms
    since the epoch. Booleans are never a timestamp."""
    att = rec()
    att["createdAt"] = True
    ok, _detail, code = merge_pr.evaluate_attestation([att], 487, NOW_MS - 7200_000)
    assert not ok
    assert code == "ATT_TIMESTAMP_MISSING", code


def test_iso_string_created_at_is_accepted_not_rejected():
    """The assembly-srv :3107 proxy returns createdAt as an ISO string
    (DBA record ca9ba66c). A real, parseable timestamp must yield a real
    verdict — not a spurious ATT_TIMESTAMP_MISSING, and not a crash."""
    att = rec(created_ms=NOW_MS - 7_200_000)
    att["createdAt"] = datetime.fromtimestamp(
        att["createdAt"] / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Genuinely older than head -> the honest verdict is STALE, not MISSING.
    ok, detail, code = merge_pr.evaluate_attestation([att], 487, NOW_MS)
    assert not ok
    assert code == "ATT_STALE_HEAD", (detail, code)
    assert "1970" not in detail


def test_snake_case_created_at_epoch_is_accepted():
    """The post-#652 point endpoint and the raw adonis handler can both
    deliver snake_case. A parseable epoch must give the honest verdict."""
    att = rec(created_ms=NOW_MS - 3600_000)
    att["created_at"] = att.pop("createdAt")
    ok, detail, code = merge_pr.evaluate_attestation(
        [att], 487, NOW_MS - 7_200_000, run_json=evidence_run_json)
    assert code != "ATT_TIMESTAMP_MISSING", code
    assert code != "ATT_STALE_HEAD", (detail, code)
    assert "1970" not in detail


def test_missing_created_at_outranks_unknown_head_date():
    """With no attestation timestamp there is nothing to compare, so
    HEAD_DATE_UNKNOWN would be equally uninformative. The dedicated code
    must win — it names the actual defect."""
    att = rec()
    del att["createdAt"]
    ok, _detail, code = merge_pr.evaluate_attestation([att], 487, None)
    assert not ok
    assert code == "ATT_TIMESTAMP_MISSING", code


def test_newest_usable_timestamp_still_wins_over_a_missing_one():
    """Regression guard on the selection key: rows missing a timestamp must
    not outrank a real one (which is what sorting on 0 would do)."""
    dated = rec(rec_id="dated01", created_ms=NOW_MS - 3600_000)
    undated = rec(rec_id="undated1")
    del undated["createdAt"]
    rows = [undated, dated]
    ok, detail, code = merge_pr.evaluate_attestation(
        rows, 487, NOW_MS - 7200_000, run_json=evidence_run_json)
    assert ok, (detail, code)
    assert "dated01" in detail


def test_timestamp_missing_code_is_registered_for_consumers():
    gc = merge_pr.gate_codes
    assert gc.ATT_TIMESTAMP_MISSING in gc.ALL_CODES
    assert gc.extract_codes(
        "[FAIL] tester attestation (ATT_TIMESTAMP_MISSING): no usable createdAt"
    ) == ["ATT_TIMESTAMP_MISSING"]


# ── gate 3z: the 990e1d07 incident rows, verbatim ─────────────────────────
#
# The residual of the 2026-09-29 merge-queue freeze (reviewer record
# 990e1d07, cause established in engineer-ii b33c6d9a): PR #642's re-issued
# attestation 07b09151 was refused with
#   "newest attestation 1970-01-01T00:00:00Z predates head commit
#    2026-09-29T01:37:41Z"
# on every janitor cycle from 05:00:25Z until #654 landed (07:40:30Z).
# These tests run the EXACT payload of that incident through the CURRENT
# gate so the epoch-0 binding cannot return silently: if the timestamp
# repair (#654) or the fail-closed evaluator (#657) ever regresses, the
# assertions below fail instead of the merge queue.
#
# Fixture values are historical, not synthetic: attestation 07b09151
# (createdAt 1790650512126 epoch-ms = 2026-09-29T02:55:12.126Z), PR #642
# head 83cea633…, head commit 2026-09-29T01:37:41Z — the same values the
# janitor journal logged, reproduced two-sided at the #648 boundary in the
# 990e1d07 investigation (hermetic A/B: pre-#648 -> ATT_NO_CI_EVIDENCE,
# at-#648 -> the 1970 ATT_STALE_HEAD).

INCIDENT_RID = "07b09151-0000-0000-0000-000000000000"
INCIDENT_ATT_MS = 1790650512126                    # 2026-09-29T02:55:12.126Z
INCIDENT_ATT_ISO = "2026-09-29T02:55:12.126Z"
INCIDENT_HEAD = "83cea63300000000000000000000000000000000"
INCIDENT_HEAD_MS = int(
    datetime(2026, 9, 29, 1, 37, 41, tzinfo=timezone.utc).timestamp() * 1000
)
INCIDENT_RUNS = ("36014200001", "36014200002")
INCIDENT_TITLE = "ATTESTATION PR #642 @83cea633 - 26/26 hermetic verified, 62/62 CI"
INCIDENT_CITATIONS = (
    "Verified via service-test-gates. CI run 36014200001 and CI run "
    "36014200002: success at head 83cea633.\n"
    "Engine-reported counts not relied on."
)


def _incident_run_json(*args):
    """gh api fake for the two run IDs the incident attestation cites."""
    args = tuple(a for a in args if not str(a).startswith("--jq"))
    q = " ".join(str(a) for a in args)
    if "36014200001" in q or "36014200002" in q:
        return {"c": "success", "s": INCIDENT_HEAD}
    raise RuntimeError(f"gh api lookup failed: {q}")


def _incident_indexed_row(**overrides):
    """GET /api/attestations?pr=642 projection on 2026-09-29 ~05:00Z:
    real epoch-ms createdAt, content truncated to empty."""
    row = {
        "id": INCIDENT_RID, "role": "tester", "recordType": "assessment",
        "createdAt": INCIDENT_ATT_MS,
        "tags": ["type:approval", "status:done", "pr:642",
                 "head:83cea633"],
        "title": INCIDENT_TITLE, "content": "",
    }
    row.update(overrides)
    return row


def _incident_point_row(**overrides):
    """GET /api/agent-records/:id as the incident-era server serialized it
    (DBA 48ac13e2 A/B, reviewer 042d3742's 'absent, not null' correction,
    tester 492b6c88's contract split): recordType camelCase, the createdAt
    key ABSENT, the timestamp parked under snake_case created_at ISO, and
    the full content with the CI citations visible. This is the exact shape
    whose hydration bound the row at epoch 0 in production."""
    row = {
        "id": INCIDENT_RID, "role": "tester",
        "recordType": "assessment",
        "created_at": INCIDENT_ATT_ISO,
        "tags": ["type:approval", "status:done", "pr:642",
                 "head:83cea633"],
        "title": INCIDENT_TITLE, "content": INCIDENT_CITATIONS,
    }
    row.update(overrides)
    return row


def _incident_http(indexed_row, point_row):
    def http_get(url):
        if "/api/attestations?pr=" in url:
            return {"items": [indexed_row],
                    "total": 1}
        if "/api/agent-records/" in url:
            return point_row
        if "/api/agent-records" in url:
            return {"items": []}
        raise RuntimeError(f"unexpected url {url}")
    return http_get


def test_incident_rows_now_pass_on_the_real_timestamp():
    """The 990e1d07 payload, run through the current gate: the #654 repair
    must re-attach the real timestamp (from the point payload's snake ISO,
    falling back to the indexed row) and the gate must PASS — the exact
    refusal of the incident ('1970 predates head') must be unreachable for
    these rows."""
    ok, detail, code = merge_pr.attestation_check(
        _incident_http(_incident_indexed_row(), _incident_point_row()),
        642, INCIDENT_HEAD_MS, head_sha=INCIDENT_HEAD,
        run_json=_incident_run_json)
    assert ok, f"epoch-0 regression: incident rows refused again: {detail}"
    assert code is None
    assert "2026-09-29T02:55:12Z" in detail, detail   # the REAL timestamp
    assert "1970" not in detail, detail
    assert "predates head commit" not in detail, detail


def test_incident_rows_without_repair_source_fail_timestamp_missing():
    """#657's half, pinned on the incident payload: with every repair
    source stripped (no indexed timestamp, no snake fallback), the gate
    must fail closed with ATT_TIMESTAMP_MISSING — never re-coerce to 0 and
    report the ATT_STALE_HEAD/1970 verdict that told the tester to
    re-attest a condition no re-attestation could fix."""
    bare = _incident_point_row()
    del bare["created_at"]                 # no snake fallback either
    indexed = _incident_indexed_row()
    del indexed["createdAt"]               # no indexed repair source either
    ok, detail, code = merge_pr.attestation_check(
        _incident_http(indexed, bare),
        642, INCIDENT_HEAD_MS, head_sha=INCIDENT_HEAD,
        run_json=_incident_run_json)
    assert not ok
    assert code == merge_pr.gate_codes.ATT_TIMESTAMP_MISSING, (detail, code)
    assert "1970" not in detail, detail
    assert "re-attesting will not clear it" in detail, detail


def test_incident_rows_still_reject_a_genuinely_wrong_head_binding():
    """No overcorrection: the fixes must not have blurred the real signal.
    The incident rows attested head 83cea633; pointing the PR at a
    different head must still yield the specific binding-variant
    ATT_STALE_HEAD verdict ('attestation head binding ... != PR head ...')
    that the janitor routes as a queue-tester action."""
    other_head = "deadbeef" + "0" * 32
    ok, detail, code = merge_pr.attestation_check(
        _incident_http(_incident_indexed_row(), _incident_point_row()),
        642, INCIDENT_HEAD_MS, head_sha=other_head,
        run_json=_incident_run_json)
    assert not ok
    assert code == merge_pr.gate_codes.ATT_STALE_HEAD, (detail, code)
    assert "attestation head binding" in detail, detail
    assert "1970" not in detail, detail


# ── gate 3e: refusal bookkeeping (--record-refusals) ─────────────────────
#
# A refusal used to exist only in the gate's stdout: the refused row kept
# status:done, so it stayed indistinguishable from an accepted successor and
# Decision 24 retirement was manual (76 accepted predecessors were still live
# when this was added). These tests pin the two halves: the refusal lands on
# the row, and a later accepted row retires it — without either write being
# able to change the gate result.

BOUND_HEAD = "a8b1dfc6" + "0" * 32


def test_refusal_tags_replace_lifecycle_and_preserve_binding():
    tags = ["type:approval", "status:done", "pr:487", "head:a8b1dfc6",
            "policy:attestation/v2", "verdict:approved"]
    out = merge_pr.refusal_tags(tags, "ATT_CI_COVERAGE", "2026-11-21T00:00:00Z")
    assert "status:done" not in out
    assert [t for t in out if t.startswith("status:")] == ["status:refused"]
    assert "gate-code:ATT_CI_COVERAGE" in out
    assert "gate-refusal-at:2026-11-21T00:00:00Z" in out
    # Binding tags survive: the refusal is about the same row, not a new one.
    assert "pr:487" in out and "head:a8b1dfc6" in out
    assert "verdict:approved" in out
    # The canonical shape needs status:done, so the marker keeps the row
    # recognisably an attestation instead of turning it invisible.
    assert "type:attestation" in out
    assert merge_pr.refusal_tags(out, "ATT_CI_COVERAGE",
                                 "2026-11-21T00:00:00Z") == out


def test_refusal_tags_leaves_exactly_one_status():
    out = merge_pr.refusal_tags(["status:blocked", "status:done", "pr:487"],
                               "ATT_VERDICT_HOLD", "T0")
    assert [t for t in out if t.startswith("status:")] == ["status:refused"]


def test_select_attestation_picks_newest_and_drops_withdrawn():
    older = rec(rec_id="old00001", created_ms=NOW_MS - 7200_000)
    newer = rec(rec_id="new00001", created_ms=NOW_MS - 60_000)
    gone = rec(rec_id="gone0001", created_ms=NOW_MS,
               tags=["type:attestation", "status:superseded", "pr:487"])
    newest, mentions, live = merge_pr.select_attestation([older, newer, gone], 487)
    assert newest["id"] == "new00001"
    assert [r["id"] for r in live] == ["old00001", "new00001"]
    assert all(r["id"] != "gone0001" for r in mentions)


def test_select_attestation_none_when_only_mentions():
    intent = {"id": "intent01", "role": "tester", "createdAt": NOW_MS,
              "tags": ["pr:487", "type:status-update"], "title": "PR #487",
              "content": "", "recordType": "engineering_log"}
    newest, mentions, _live = merge_pr.select_attestation([intent], 487)
    assert newest is None and len(mentions) == 1


def test_refused_predecessors_retires_every_refused_row_for_the_pr():
    acc = rec(rec_id="acc00001",
              tags=["type:attestation", "status:done", "pr:487", "head:a8b1dfc6"])
    same_head = rec(rec_id="ref00001",
                    tags=["type:attestation", "status:refused",
                          "gate-code:ATT_CI_COVERAGE", "pr:487", "head:a8b1dfc6"])
    other_head = rec(rec_id="ref00002",
                     tags=["type:attestation", "status:refused", "pr:487",
                           "head:ffff0000"])
    not_refused = rec(rec_id="ok000001",
                      tags=["type:attestation", "status:done", "pr:487",
                            "head:a8b1dfc6"])
    out = merge_pr.refused_predecessors(
        [acc, same_head, other_head, not_refused], 487, acc)
    assert [r["id"] for r in out] == ["ref00001", "ref00002"]


def test_refused_predecessors_retires_a_stale_head_refusal():
    """ATT_STALE_HEAD is the common case: the row attested a head that a push
    has since replaced, so its head: tag can never match the successor's.
    Head scoping left exactly these refusals live forever."""
    acc = rec(rec_id="acc00001",
              tags=["type:attestation", "status:done", "pr:487",
                    "head:a8b1dfc6"])
    stale = rec(rec_id="ref00003",
                tags=["type:attestation", "status:refused",
                      "gate-code:ATT_STALE_HEAD", "pr:487", "head:0000aaaa"])
    out = merge_pr.refused_predecessors([acc, stale], 487, acc)
    assert [r["id"] for r in out] == ["ref00003"]
    calls = []
    bk = merge_pr.attestation_bookkeeping(
        http_patch=lambda url, payload: None,
        supersede=lambda old, new, why: (calls.append((old, new)) or (True, "")))
    note = bk([acc, stale], 487, True, None, BOUND_HEAD)
    assert calls == [("ref00003", "acc00001")]
    assert "retired 1 refused predecessor(s) ref00003" in note


def test_duplicate_attestations_returns_same_head_live_rows():
    """#1044 shape: three live status:done duplicates for one head, only the
    newest is authoritative; the older same-head rows are duplicates."""
    acc = rec(rec_id="acc00001",
              tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    dup1 = rec(rec_id="dup00001",
               tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    dup2 = rec(rec_id="dup00002",
               tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    out = merge_pr.duplicate_attestations([acc, dup1, dup2], 487, acc, "bfac2dcf7")
    assert [r["id"] for r in out] == ["dup00001", "dup00002"]


def test_duplicate_attestations_excludes_other_heads_and_withdrawn():
    acc = rec(rec_id="acc00001",
              tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    other_head = rec(rec_id="old00001",
                     tags=["type:approval", "status:done", "pr:487", "head:0000aaaa"])
    retired = rec(rec_id="ret00001",
                  tags=["type:approval", "status:retired", "pr:487", "head:bfac2dcf7"])
    refused = rec(rec_id="ref00001",
                  tags=["type:attestation", "status:refused", "pr:487", "head:bfac2dcf7"])
    other_pr = rec(rec_id="prt00001", title="no number here",
                   tags=["type:approval", "status:done", "pr:999", "head:bfac2dcf7"])
    out = merge_pr.duplicate_attestations(
        [acc, other_head, retired, refused, other_pr], 487, acc, "bfac2dcf7")
    assert out == []


def test_duplicate_attestations_counts_untagged_candidate_when_accepted_has_head():
    """No head: tag on the candidate means no binding to disprove it —
    same additive fallthrough as the gate's head check."""
    acc = rec(rec_id="acc00001",
              tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    untagged = rec(rec_id="unt00001",
                   tags=["type:approval", "status:done", "pr:487"])
    out = merge_pr.duplicate_attestations([acc, untagged], 487, acc, "bfac2dcf7")
    assert [r["id"] for r in out] == ["unt00001"]


def test_bookkeeping_retires_duplicates_under_accepted_successor():
    acc = rec(rec_id="acc00001",
              tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    dup = rec(rec_id="dup00001",
              tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    calls = []
    bk = merge_pr.attestation_bookkeeping(
        http_patch=lambda url, payload: None,
        supersede=lambda o, n, w: (calls.append((o, n, w)) or (True, "")))
    note = bk([acc, dup], 487, True, None, "bfac2dcf7")
    assert [(c[0], c[1]) for c in calls] == [("dup00001", "acc00001")]
    assert "duplicate live attestation" in calls[0][2]
    assert "retired 1 duplicate attestation(s) dup00001" in note


def test_bookkeeping_retires_duplicates_without_record_refusals():
    """Duplicate retirement is unconditional (#1046 top-ranked follow-up).

    A tester retry leaves a same-head row behind; only the newest is the
    gate's answer, so gating an attested PR must clean it up even when the
    caller never passed --record-refusals. Refusal tagging is the half that
    writes a verdict, and it stays opt-in.
    """
    acc = rec(rec_id="acc00001",
              tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    dup = rec(rec_id="dup00001",
              tags=["type:approval", "status:done", "pr:487", "head:bfac2dcf7"])
    calls = []

    def no_patch(url, payload):
        raise AssertionError(f"refusal bookkeeping must stay opt-in: {payload}")

    bk = merge_pr.attestation_bookkeeping(
        http_patch=no_patch,
        supersede=lambda o, n, w: (calls.append((o, n, w)) or (True, "")),
        retire_refusals=False)
    note = bk([acc, dup], 487, True, None, "bfac2dcf7")
    assert [(c[0], c[1]) for c in calls] == [("dup00001", "acc00001")]
    assert "retired 1 duplicate attestation(s) dup00001" in note


def test_bookkeeping_without_record_refusals_leaves_refused_rows_alone():
    """The refusal half stays behind the flag: a refused row is evidence for
    the refusal path, not residue, and the janitor's check-only cycle must not
    supersede it unless it asked for that."""
    acc = rec(rec_id="acc00001",
              tags=["type:attestation", "status:done", "pr:487", "head:a8b1dfc6"])
    ref = rec(rec_id="ref00001",
              tags=["type:attestation", "status:refused",
                    "gate-code:ATT_CI_COVERAGE", "pr:487", "head:a8b1dfc6"])
    calls = []
    bk = merge_pr.attestation_bookkeeping(
        http_patch=lambda url, payload: None,
        supersede=lambda o, n, w: (calls.append((o, n)) or (True, "")),
        retire_refusals=False)
    assert bk([acc, ref], 487, True, None, BOUND_HEAD) == ""
    assert calls == []


def test_bookkeeping_without_record_refusals_never_records_a_refusal():
    row = rec(rec_id="eeee5555",
              tags=["type:approval", "status:done", "pr:487"])
    patches = []
    bk = merge_pr.attestation_bookkeeping(
        http_patch=lambda url, payload: patches.append(payload),
        supersede=lambda *a: (True, ""),
        retire_refusals=False)
    assert bk([row], 487, False, "ATT_CI_COVERAGE", BOUND_HEAD) == ""
    assert patches == []


def test_evaluate_retires_duplicates_even_when_record_refusals_is_off(monkeypatch):
    """End-to-end wiring: evaluate() installs bookkeeping on every call, so a
    same-head duplicate is retired on a passing gate with the default
    (check-only, no --record-refusals) invocation."""
    calls = []
    real = merge_pr.attestation_bookkeeping

    def bookkeeping_with_fakes(**kwargs):
        # evaluate() must ask for bookkeeping on EVERY run; only the refusal
        # half is keyed to --record-refusals.
        assert kwargs.get("retire_refusals") is False, kwargs
        kwargs["supersede"] = lambda old, new, why: (
            calls.append((old, new)) or (True, ""))

        def no_patch(url, payload):
            raise AssertionError(f"refusal bookkeeping must stay opt-in: {payload}")

        kwargs["http_patch"] = no_patch
        return real(**kwargs)

    monkeypatch.setattr(merge_pr, "attestation_bookkeeping", bookkeeping_with_fakes)
    dup = rec(rec_id="dup00001", created_ms=NOW_MS - 7200_000,
              tags=["type:approval", "status:done", "pr:487", "head:a8b1dfc6"])
    acc = rec(rec_id="acc00001", created_ms=NOW_MS - 3600_000,
              tags=["type:approval", "status:done", "pr:487", "head:a8b1dfc6"])
    run_json, http_get = make_fakes(records=[dup, acc])
    gates, _ = merge_pr.evaluate(487, run_json=run_json, http_get=http_get, env={})
    assert all(g.passed for g in gates), [g.detail for g in gates]
    assert calls == [("dup00001", "acc00001")]
    assert "retired 1 duplicate attestation(s) dup00001" in gates[2].detail


def test_record_refusal_patches_the_row_and_never_raises():
    calls = []
    row = rec(rec_id="bbbb2222",
              tags=["type:approval", "status:done", "pr:487"])
    ok, err = merge_pr.record_refusal(
        lambda url, payload: calls.append((url, payload)),
        row, "ATT_CI_COVERAGE", "2026-11-21T00:00:00Z")
    assert ok and not err
    assert calls[0][0].endswith("/api/agent-records/bbbb2222")
    assert merge_pr.REFUSAL_STATUS in calls[0][1]["tags"]

    def down(url, payload):
        raise RuntimeError("nebula unreachable")
    ok2, err2 = merge_pr.record_refusal(down, row, "ATT_CI_COVERAGE")
    assert not ok2 and "nebula unreachable" in err2


def test_bookkeeping_retires_refused_row_under_accepted_successor():
    acc = rec(rec_id="acc00001",
              tags=["type:attestation", "status:done", "pr:487", "head:a8b1dfc6"])
    ref = rec(rec_id="ref00001",
              tags=["type:attestation", "status:refused",
                    "gate-code:ATT_CI_COVERAGE", "pr:487", "head:a8b1dfc6"])
    calls = []

    def supersede(old, new, why):
        calls.append((old, new, why))
        return True, ""

    bk = merge_pr.attestation_bookkeeping(
        http_patch=lambda url, payload: None, supersede=supersede)
    note = bk([acc, ref], 487, True, None, BOUND_HEAD)
    assert [(c[0], c[1]) for c in calls] == [("ref00001", "acc00001")]
    assert "accepted acc00001" in calls[0][2]
    assert "retired 1 refused predecessor(s) ref00001" in note


def test_bookkeeping_records_refusal_but_keeps_the_gate_verdict():
    row = rec(rec_id="cccc3333",
              tags=["type:approval", "status:done", "pr:487"])
    patched = []
    bk = merge_pr.attestation_bookkeeping(
        http_patch=lambda url, payload: patched.append(payload),
        supersede=lambda *a: (True, ""))
    note = bk([row], 487, False, "ATT_CI_COVERAGE", BOUND_HEAD)
    assert "refusal ATT_CI_COVERAGE recorded on cccc3333" in note
    assert patched and merge_pr.REFUSAL_STATUS in patched[0]["tags"]


def test_bookkeeping_is_silent_when_no_row_or_no_code():
    bk = merge_pr.attestation_bookkeeping()
    assert bk([], 487, False, "ATT_MISSING", BOUND_HEAD) == ""
    row = rec(rec_id="dddd4444")
    assert bk([row], 487, False, "CI_FAIL", BOUND_HEAD) == ""


def test_apply_bookkeeping_swallows_failures_and_keeps_detail():
    def boom(*args):
        raise RuntimeError("bookkeeping exploded")
    detail = merge_pr._apply_bookkeeping(
        boom, [], 487, False, "ATT_MISSING", BOUND_HEAD, "base detail")
    assert detail.startswith("base detail")
    assert "bookkeeping skipped" in detail
    assert merge_pr._apply_bookkeeping(
        None, [], 487, False, None, None, "base detail") == "base detail"
