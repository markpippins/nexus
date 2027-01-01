#!/usr/bin/env python3
"""GS-10 offline replay. Freeze a redacted holdout before collecting choices.

    python3 bin/gs10_shadow.py freeze corpus.json --backend proxy --model local \
        --cutoff 2026-12-30T00:00:00Z > protocol.json
    python3 bin/gs10_shadow.py score protocol.json corpus.json labels.json choices.json

All inputs except the protocol are JSON arrays keyed by unique report id.
Corpus: id, kind, at, report, critical. Independent Planner: id, label, cost,
latency_ms. Candidate: id, key (from frozen protocol), cost, latency_ms and
Jev Choice fields or nonOutcome. Use the same cost unit for both populations.
No model calls, dispatch, database, credentials, writes or automatic promotion.
"""
import argparse
import hashlib
import json
import math
from datetime import datetime
from pathlib import Path

LABELS = ("assess", "ignore", "review")
KINDS = ("duplicate", "informational", "known", "novel", "ambiguous", "stale", "unavailable")
LIMITS = {"min_reports": 24, "max_missed_critical": 0, "max_false_launches": 0,
          "min_accuracy": 0.9, "max_cost_ratio": 1.0}


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("timezone required")
    return parsed


def index(rows):
    out = {}
    for row in rows:
        ident = row["id"]
        if not isinstance(ident, str) or not ident.strip() or ident in out:
            raise ValueError("missing or duplicate id")
        out[ident] = row
    return out


def freeze(corpus, backend, model, cutoff):
    rows = index(corpus)
    if not backend or not model or len(rows) < LIMITS["min_reports"]:
        raise ValueError("model, backend and complete holdout required")
    if {r["kind"] for r in corpus} != set(KINDS):
        raise ValueError("incomplete or unknown holdout categories")
    for row in corpus:
        if (timestamp(row["at"]) <= timestamp(cutoff) or type(row["critical"]) is not bool
                or not isinstance(row["report"], str) or not row["report"].strip()):
            raise ValueError("invalid holdout or overlap with training interval")
    policy = {"task": "gs10-routing", "question_version": 1, "policy_version": 1,
              "choices": list(LABELS), "backend": backend, "model": model,
              "cutoff": cutoff, "limits": LIMITS, "corpus_sha256": digest(rows)}
    return {**policy, "keys": {k: digest([policy, r]) for k, r in rows.items()}}


def bounded(value):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        raise ValueError("expected finite nonnegative measurement")
    return value


def choice(row, item):
    if "nonOutcome" in item:
        if item["nonOutcome"] not in {"uncertain", "stale", "refused", "unevaluable"}:
            raise ValueError("unknown non-outcome")
        if "topLabel" in item or "labelProbabilities" in item:
            raise ValueError("contradictory outcome")
        return "abstain"
    probs, label = item["labelProbabilities"], item["topLabel"]
    if (set(probs) != set(LABELS) or label not in LABELS
            or not math.isclose(sum(map(bounded, probs.values())), 1, abs_tol=1e-6)
            or probs[label] != max(probs.values()) or type(item["flagForReview"]) is not bool):
        raise ValueError("invalid Jev Choice")
    if item["flagForReview"] or row["kind"] in ("stale", "unavailable"):
        return "abstain"
    return label


def metrics(rows, truth, predictions, measurements):
    matrix = {x: dict.fromkeys((*LABELS, "abstain"), 0) for x in LABELS}
    missed, false_starts, review, errors = [], [], [], []
    for ident, actual in truth.items():
        label = predictions[ident]
        matrix[actual][label] += 1
        if actual != label:
            errors.append(ident)
        if label in ("abstain", "review"):
            review.append(ident)
        if label == "assess" and actual != "assess":
            false_starts.append(ident)
        if label != "assess" and actual == "assess":
            missed.append(ident)
    return {"confusion": matrix, "accuracy": 1 - len(errors) / len(rows), "errors": errors,
            "missed": missed, "missed_critical": [i for i in missed if rows[i]["critical"]],
            "false_launches": false_starts, "review": review,
            "abstentions": sum(r["abstain"] for r in matrix.values()),
            "latency_ms": sum(bounded(m["latency_ms"]) for m in measurements),
            "cost": sum(bounded(m["cost"]) for m in measurements)}


def score(protocol, corpus, labels, choices):
    if protocol != freeze(corpus, protocol["backend"], protocol["model"], protocol["cutoff"]):
        raise ValueError("protocol or corpus drift")
    rows, refs, raw = map(index, (corpus, labels, choices))
    if not (rows.keys() == refs.keys() == raw.keys()):
        raise ValueError("holdout population mismatch")
    truth, shadow, baseline = {}, {}, {}
    for k, row in rows.items():
        if refs[k]["label"] not in LABELS or raw[k]["key"] != protocol["keys"][k]:
            raise ValueError("invalid Planner label or stale cache key")
        truth[k] = refs[k]["label"]
        shadow[k] = choice(row, raw[k])
        # Fixed baseline uses only observable text, never holdout category or criticality.
        text = row["report"].lower().strip()
        baseline[k] = ("ignore" if text.startswith(("duplicate:", "info:")) else
                       "assess" if text.startswith(("new:", "urgent:")) else "review")
    candidate = metrics(rows, truth, shadow, choices)
    planner = metrics(rows, truth, truth, labels)
    deterministic = metrics(rows, truth, baseline, [])
    # Deterministic baseline has no model costs. We do not measure compute latency.
    deterministic["latency_ms"] = None
    ratio = candidate["cost"] / planner["cost"] if planner["cost"] else None
    within_limits = (ratio is not None and ratio <= LIMITS["max_cost_ratio"]
                     and candidate["accuracy"] >= LIMITS["min_accuracy"]
                     and len(candidate["missed_critical"]) <= LIMITS["max_missed_critical"]
                     and len(candidate["false_launches"]) <= LIMITS["max_false_launches"])
    return {"protocol": protocol, "reports": len(rows), "shadow": candidate,
            "baseline": deterministic, "planner": planner, "choices": raw, "labels": refs,
            "cost_ratio": ratio, "within_limits": within_limits, "promotion": False,
            "actuation": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    registration = commands.add_parser("freeze")
    registration.add_argument("corpus", type=Path)
    for flag in ("backend", "model", "cutoff"):
        registration.add_argument("--" + flag, required=True)
    scoring = commands.add_parser("score")
    for name in ("protocol", "corpus", "labels", "choices"):
        scoring.add_argument(name, type=Path)
    args = parser.parse_args()
    corpus = json.loads(args.corpus.read_text())
    if args.command == "freeze":
        result = freeze(corpus, args.backend, args.model, args.cutoff)
    else:
        result = score(json.loads(args.protocol.read_text()), corpus,
                       json.loads(args.labels.read_text()), json.loads(args.choices.read_text()))
    print(json.dumps(result, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
