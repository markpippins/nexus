"""Hermetic GS-09 driver and GS-10 evidence tests. No DB or service access."""
import copy
import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gs09_planner as planner
import gs10_shadow as shadow


class Lane:
    scope = "gs09-fixture"
    locked = False

    def __init__(self):
        self.reports = [("source", ["obligation:1"], "Review this synthetic result")]
        self.records = []
        self.budget = {"planner": 2, "reviewer": 1}

    def acquire(self):
        return not self.locked

    def inbox(self):
        return self.reports

    def journal(self):
        return copy.deepcopy(self.records)

    def save(self, event):
        self.records.append(copy.deepcopy(event))

    @contextmanager
    def reserve(self, role):
        before = self.budget[role]
        try:
            yield self.debit(role)
        except planner.NotSubmitted:
            self.budget[role] = before
            raise

    def debit(self, role):
        if not self.budget[role]:
            return None
        self.budget[role] -= 1
        return {"expires": time.time() + 30, "model": "fixture", "consumed": 1,
                "lease": role, "holder": "fixture", "before": 0, "job_id": str(uuid4())}

    def accounted(self, grant):
        return True


class Harness:
    def __init__(self):
        self.replies = [{"request": "reviewer", "question": "Valid?"},
                        {"disposition": "resolved", "answer": "Yes"},
                        {"disposition": "finished", "reason": "Resolved"}]
        self.jobs = {}

    def __call__(self, port, path, data=None):
        assert port == 3420
        if path == "/health":
            return {"gs09": "scoped-v1"}
        if data:
            assert path == "/run-direct" and data["async"]
            job = data["gs09"]["job_id"]
            assert job not in self.jobs
            answer = self.replies[len(self.jobs)]
            message = {"type": "item.completed",
                       "item": {"type": "agent_message", "text": json.dumps(answer)}}
            self.jobs[job] = dict(job_id=job, role=data["role"], state="completed",
                                  model_used="fixture", stdout=json.dumps(message), exit_code=0)
            return {"job_id": job}
        return {"job": self.jobs[path.split("/")[-1]]}


def run(lane, harness, trigger="timer", paused=False):
    return planner.tick(lane, trigger, 120, call=harness, paused=lambda: paused)


def test_racing_timer_duplicate_and_conflict():
    lane, harness = Lane(), Harness()
    lane.locked = True
    assert run(lane, harness)["status"] == "busy"
    lane.locked = False
    result = run(lane, harness, "report")
    assert result["status"] == "finished"
    assert result["jobs"] == list(harness.jobs)
    assert [j["role"] for j in harness.jobs.values()] == ["planner", "reviewer", "planner"]
    assert result["answers"][1]["answer"] == "Yes"
    lane.reports += [("duplicate", *lane.reports[0][1:]), ("conflict", ["obligation:1"], "changed")]
    assert run(lane, harness)["status"] == "duplicate"
    assert run(lane, harness)["status"] == "conflict"
    assert run(lane, harness)["status"] == "empty"
    assert len(harness.jobs) == 3 and sum(lane.budget.values()) == 0


def test_pause_then_resume_and_empty_window():
    lane, harness = Lane(), Harness()
    assert run(lane, harness, paused=True)["reason"] == "paused"
    assert lane.budget["planner"] == 2 and not harness.jobs
    assert run(lane, harness)["status"] == "finished"
    lane.reports = []
    assert run(lane, harness)["status"] == "empty"


def test_denied_reviewer_lease_preserves_pending_answer():
    lane, harness = Lane(), Harness()
    lane.budget["reviewer"] = 0
    assert run(lane, harness)["stage"] == "review"
    assert run(lane, harness)["status"] == "pending"
    assert len(harness.jobs) == 1
    lane.budget["reviewer"] = 1
    assert run(lane, harness)["status"] == "finished"


def test_registration_failure_and_recovery():
    lane, harness = Lane(), Harness()

    def offline(*args):
        if args[1] == "/health":
            return harness(*args)
        raise ConnectionRefusedError()

    assert run(lane, offline)["status"] == "pending"
    # An unregistered request must not bypass the real budget.
    assert lane.budget["planner"] == 2
    assert run(lane, harness)["status"] == "finished"


def test_unknown_submission_never_reissued():
    lane, harness = Lane(), Harness()

    lane.registered = lambda grant, role: grant["job_id"] in harness.jobs

    def timeout(*args):
        result = harness(*args)
        if args[1] == "/health":
            return result
        raise TimeoutError()

    with pytest.raises(TimeoutError):
        run(lane, timeout)
    assert run(lane, harness)["status"] == "finished"
    assert len(harness.jobs) == 3


def test_old_harness_has_no_permission_to_launch():
    lane = Lane()
    assert run(lane, lambda port, path: {})["status"] == "pending"
    assert lane.budget["planner"] == 2


def test_crash_before_registration_reuses_request_id():
    lane, harness = Lane(), Harness()
    lane.registered = lambda grant, role: grant["job_id"] in harness.jobs

    def crash(port, path, data=None):
        if data:
            raise TimeoutError()
        return harness(port, path)

    with pytest.raises(TimeoutError):
        run(lane, crash)
    grant = lane.records[-1]["grant"]
    lane.budget["planner"] = 2  # no committed reservation
    assert run(lane, harness, paused=True)["status"] == "pending"
    assert not harness.jobs
    assert run(lane, harness)["status"] == "finished"
    assert list(harness.jobs)[0] == grant["job_id"]


def test_recover_bound_job_after_crash():
    lane, harness = Lane(), Harness()

    def crash(port, path, data=None):
        if not data and path != "/health":
            raise TimeoutError()
        return harness(port, path, data)

    with pytest.raises(TimeoutError):
        run(lane, crash)
    assert run(lane, harness)["status"] == "finished"
    assert len(harness.jobs) == 3


def test_deadline_and_expiry_withhold_launch():
    lane, harness = Lane(), Harness()
    lane.debit = lambda role: {"expires": time.time() - 1}
    assert run(lane, harness)["status"] == "pending"
    lane.records[-1]["deadline"] = time.time() - 1
    assert run(lane, harness)["status"] == "deferred"
    assert not harness.jobs


@pytest.mark.parametrize("answer", [{"request": "admin", "question": "bad"},
                                    {"request": "reviewer", "question": ""}, {}])
def test_untrusted_plan_never_selects_an_arbitrary_role(answer):
    lane, harness = Lane(), Harness()
    harness.replies[0] = answer
    assert run(lane, harness)["status"] == "deferred"
    assert len(harness.jobs) == 1


def fixture():
    corpus = [dict(id=str(i), kind=shadow.KINDS[i % 7], critical=i == 0, report="info: report",
                   at="2027-01-01T01:00:00Z") for i in range(24)]
    protocol = shadow.freeze(corpus, "proxy", "fixture", "2027-01-01T00:00:00Z")
    labels = [dict(id=r["id"], label="assess" if r["critical"] else "ignore",
                   latency_ms=20, cost=2) for r in corpus]
    choices = [dict(id=r["id"], key=protocol["keys"][r["id"]], latency_ms=5, cost=1,
                    labelProbabilities={"assess": 0, "ignore": 1, "review": 0},
                    topLabel="ignore", flagForReview=False) for r in corpus]
    return protocol, corpus, labels, choices


def test_replay_coverage_cost_abstention_and_no_promotion():
    protocol, corpus, labels, choices = fixture()
    choices[1]["flagForReview"] = True
    choices[2].update(topLabel="assess", labelProbabilities={"assess": 1, "ignore": 0, "review": 0})
    choices[6] = {k: choices[6][k] for k in ("id", "key", "cost", "latency_ms")}
    choices[6]["nonOutcome"] = "unevaluable"
    summary = shadow.score(protocol, corpus, labels, choices)
    result = summary["shadow"]
    assert result["missed_critical"] == ["0"]
    assert result["false_launches"] == ["2"]
    assert result["abstentions"] == 7 and "6" in result["review"]
    assert result["latency_ms"] == 120 and summary["cost_ratio"] == 0.5
    assert not summary["actuation"] and not summary["promotion"] and not summary["within_limits"]
    assert summary["baseline"]["missed"] == ["0"]


def test_tail_or_backend_change_invalidates_key():
    protocol, corpus, *_ = fixture()
    corpus[0]["report"] = "x" * 100000
    k = shadow.freeze(corpus, "proxy", "fixture", protocol["cutoff"])["keys"]["0"]
    corpus[0]["report"] += "!"
    assert k != shadow.freeze(corpus, "proxy", "fixture", protocol["cutoff"])["keys"]["0"]
    assert k != shadow.freeze(corpus, "hosted", "fixture", protocol["cutoff"])["keys"]["0"]


@pytest.mark.parametrize("failure", ["stale", "late", "drift", "nan", "missing", "duplicate",
                                     "unknown", "probability", "small"])
def test_invalid_evidence_rejected(failure):
    protocol, corpus, labels, choices = fixture()
    if failure == "stale":
        choices[0]["key"] = "stale"
    elif failure == "late":
        corpus[0]["at"] = protocol["cutoff"]
    elif failure == "drift":
        protocol["model"] = "changed"
    elif failure == "nan":
        choices[0]["latency_ms"] = float("nan")
    elif failure == "missing":
        labels.pop()
    elif failure == "duplicate":
        choices.append(choices[0])
    elif failure == "unknown":
        labels[0]["label"] = "launch"
    elif failure == "small":
        corpus.pop()
    else:
        choices[0]["labelProbabilities"]["assess"] = 1.1
    with pytest.raises(ValueError):
        shadow.score(protocol, corpus, labels, choices)


def test_invalid_report_never_starves_later_work():
    lane, harness = Lane(), Harness()
    lane.reports.insert(0, ("malformed", [], "No obligation"))
    assert run(lane, harness)["status"] == "invalid"
    assert run(lane, harness)["status"] == "finished"


def test_paused_after_reservation_does_not_charge():
    lane, harness = Lane(), Harness()
    checks = iter([False, True])
    assert planner.tick(lane, "timer", 20, call=harness, paused=lambda: next(checks))["status"] == "pending"
    assert not harness.jobs and lane.budget["planner"] == 2


def test_budget_evidence_required_before_launching_next_role():
    lane, harness = Lane(), Harness()
    lane.accounted = lambda grant: False
    assert run(lane, harness)["reason"] == "unverified budget delta"
    assert len(harness.jobs) == 1


def test_registered_job_with_missing_output_defers_without_replay():
    lane, harness = Lane(), Harness()

    def restarted(port, path, data=None):
        if path.startswith("/jobs/"):
            raise planner.MissingJob()
        return harness(port, path, data)

    assert run(lane, restarted)["reason"] == "registered job output unavailable"
    assert run(lane, harness)["status"] == "empty"
    assert len(harness.jobs) == 1


def test_bound_job_deadline_cancels_only_registered_attempt():
    lane, harness = Lane(), Harness()
    interrupted = []

    def crash(port, path, data=None):
        if path.endswith("/interrupt"):
            interrupted.append(path)
            return {}
        if path.startswith("/jobs/"):
            raise TimeoutError()
        return harness(port, path, data)

    with pytest.raises(TimeoutError):
        run(lane, crash)
    lane.records[-1]["deadline"] = time.time() - 1
    assert run(lane, crash)["status"] == "deferred"
    assert interrupted == ["/jobs/" + next(iter(harness.jobs)) + "/interrupt"]
    assert len(harness.jobs) == 1


@pytest.mark.parametrize("change", ["retag", "rewrite"])
def test_invalidated_receipt_retains_original_obligation(change):
    lane, harness = Lane(), Harness()
    original, tags, body = lane.reports[0]
    assert run(lane, harness)["status"] == "finished"
    # Enough fresh budget to dispatch again if ownership was lost.
    lane.budget = {"planner": 2, "reviewer": 1}
    retry = Harness()
    lane.reports = [(original, ["obligation:2"], body) if change == "retag"
                    else (original, tags, "changed")]
    assert run(lane, retry)["status"] == "invalid"
    # The original may even have left the inbox. The journal still owns it.
    lane.reports = [("copy", tags, body), ("different", tags, "changed")]
    assert run(lane, retry, "report")["status"] == "duplicate"
    assert run(lane, retry)["status"] == "conflict"
    assert run(lane, retry)["status"] == "empty"
    assert not retry.jobs
    assert lane.budget == {"planner": 2, "reviewer": 1}


def test_journal_requires_role_private_core_route(monkeypatch):
    calls = []
    monkeypatch.setattr(planner, "local", lambda *args: calls.append(args))
    lane = planner.Lane(type("DB", (), {"cursor": lambda self: None})(), "gs09-test", "holder")
    event = {"status": "bound", "jobs": ["job"]}
    lane.save(event)
    [(port, path, record)] = calls
    assert (port, path) == (18092, "/api/agent-records/role-private")
    assert record["role"] == "planner" and record["recordType"] == "engineering_log"
    assert record["model"] == planner.MODEL
    assert "gs09-ledger:gs09-test" in record["tags"]
    assert json.loads(record["content"]) == event
