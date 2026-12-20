"""Hermetic Aegis three-tier read parity evidence."""
import importlib.util
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

spec = importlib.util.spec_from_file_location(
    "aegis_registry_parity", Path(__file__).resolve().parents[1] / "aegis_registry_parity.py")
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

ORIGINS = {name: f"http://{name}" for name in probe.ROUTES}
ROW = {"id": "r1", "version": "1.0", "updated_at": "2026-12-19T12:00:00Z",
       "name": "test", "is_active": True, "tla_plus_source": "internal source"}
OTHER = dict(ROW, id="r2")
BASE = {"items": [ROW, OTHER]}


def run(target, baseline=BASE):
    return probe.check(ORIGINS, fetch=lambda url, timeout: target if url.startswith("http://jvm") else baseline)


def test_routes_order_timeout_and_evidence():
    seen = []

    def fetch(url, timeout):
        assert timeout == 1.5
        seen.append(url)
        return BASE

    result = probe.check(ORIGINS, 1.5, fetch)
    urls = ["http://typescript/api/registries", "http://moleculer/api/registries",
            "http://jvm/api/aegis/registries"]
    assert seen == urls + urls[::-1]
    assert result["status"] == "match"
    for source in result["sources"].values():
        first, last = source["samples"]
        assert first["count"] == 2
        assert first["revisions_sha256"] == last["revisions_sha256"]
        assert first["response_sha256"] == last["response_sha256"]
    assert "internal source" not in json.dumps(result)


@pytest.mark.parametrize("payload", [
    None, [], {}, {"items": []}, {"items": [None]}, {"items": [ROW, ROW]},
    {"items": [dict(ROW, id=" ")]}, {"items": [dict(ROW, version=None)]},
    {"items": [dict(ROW, updated_at="")]}, {"items": [dict(ROW, value=float("nan"))]},
])
def test_even_identical_invalid_payloads_are_inconclusive(payload):
    result = run(payload, payload)
    assert result["status"] == "incomplete"
    assert not result["comparisons"]


def test_skew_distinct_from_same_revision_disagreement():
    result = run({"items": [dict(ROW, version="2"), dict(OTHER, id="r3")]})
    assert result["status"] == "different_snapshots"
    diff = result["comparisons"]["jvm"]
    assert (diff["revision_skew"], diff["missing"], diff["extra"]) == (["r1"], ["r2"], ["r3"])
    assert not any(result["comparisons"]["moleculer"].values())


def test_no_lossy_normalization_or_source_leak():
    target = {"items": [OTHER, dict(ROW, is_active=1, description=None, tla_plus_source="private")],
              "next": None}
    result = run(target)
    assert result["status"] == "different_responses"
    diff = result["comparisons"]["jvm"]
    assert diff["changed_fields"] == {"r1": ["description", "is_active", "tla_plus_source"]}
    assert diff["order_changed"]
    assert diff["envelope_fields"] == ["next"]
    assert "private" not in json.dumps(result)


def test_different_second_read_defers_comparison():
    samples = iter([BASE] * 5 + [{"items": [ROW]}])
    result = probe.check(ORIGINS, fetch=lambda *_: next(samples))
    assert result["status"] == "unstable"
    assert not result["comparisons"]


@pytest.mark.parametrize("error", [TimeoutError("secret"), HTTPError("url", 403, "secret", {}, None)])
def test_unavailable_preserves_other_tier_evidence(error):
    def fetch(url, timeout):
        if url.startswith("http://moleculer"):
            raise error
        return BASE
    result = probe.check(ORIGINS, fetch=fetch)
    assert result["status"] == "incomplete"
    assert result["sources"]["jvm"]["samples"][1]["count"] == 2
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize("args", [["--jvm", "https://a:b@host"], ["--jvm", "file:///tmp/a"],
                                  ["--timeout", "nan"], ["--timeout", "0"],
                                  ["--typescript", "http://HOST:80/", "--jvm", "http://host"]])
def test_invalid_options_fail_before_reads(args):
    with pytest.raises(SystemExit) as exc:
        probe.main(args)
    assert exc.value.code == 2


@pytest.mark.parametrize("status,code", [("match", 0), ("different_responses", 1),
                                         ("different_snapshots", 2), ("unstable", 2), ("incomplete", 2)])
def test_exit_codes_and_json(monkeypatch, capsys, status, code):
    monkeypatch.setattr(probe, "check", lambda *_: {"status": status})
    assert probe.main([]) == code
    assert json.loads(capsys.readouterr().out)["status"] == status

def test_duplicate_fields_cannot_be_silently_overwritten():
    with pytest.raises(ValueError, match="duplicate JSON member"):
        json.loads('{"items": [], "items": [{"id": "a"}]}', object_pairs_hook=probe.unique_fields)
