"""Hermetic guards for the promotion INSERT's psql-variable contract.

P4a (plan 8261650 / #1035): ``create_requirement`` used to interpolate the
candidate title and description into the SQL text, escaping only single
quotes. Values now travel through psql ``-v`` variables referenced as
``:'name'`` inside a STATIC statement, so a title cannot change the shape of
the INSERT at all.

These tests drive ``psql`` and ``create_requirement`` with ``subprocess.run``
patched, so they are hermetic (no docker, no database).
"""

from __future__ import annotations

import json
import subprocess
import uuid
from unittest.mock import patch

import pytest

from tackle import intent_requirement_promote as promote


class _Completed:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_psql_passes_variables_as_psql_v_args():
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _Completed(stdout="  result\n")

    with patch.object(promote.subprocess, "run", side_effect=fake_run):
        rc, out, err = promote.psql("SELECT 1;", variables={"title": "a b", "id": "x"})

    assert (rc, out, err) == (0, "result", "")
    assert captured["kwargs"]["input"] == "SELECT 1;"
    args = captured["args"]
    assert "-v" in args and "title=a b" in args and "id=x" in args
    # The SQL text is static: variables are never interpolated into it.
    assert "a b" not in captured["kwargs"]["input"]


def test_psql_without_variables_adds_no_v_args():
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        return _Completed(stdout="ok")

    with patch.object(promote.subprocess, "run", side_effect=fake_run):
        assert promote.psql("SELECT 1;") == (0, "ok", "")
    assert "-v" not in captured["args"]


def test_psql_timeout_is_reported_as_a_failed_call():
    def fake_run(args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout", 30))

    with patch.object(promote.subprocess, "run", side_effect=fake_run):
        assert promote.psql("SELECT 1;") == (1, "(timeout)", "")


def _candidate(**over):
    candidate = {
        "id": str(uuid.uuid4()),
        "title": "Adopt the thing's contract",
        "intent_description": "why it matters",
        "system_id": None,
        "subsystem_id": None,
        "feature_id": None,
        "cpf": 0.9,
        "candidate_tags": ["t1"],
    }
    candidate.update(over)
    return candidate


def test_create_requirement_dry_run_returns_an_id_without_sql():
    with patch.object(promote.subprocess, "run") as run:
        req_id = promote.create_requirement(_candidate(), dry_run=True)
    run.assert_not_called()
    uuid.UUID(req_id)


def test_create_requirement_keeps_caller_values_out_of_the_sql_text():
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["sql"] = kwargs["input"]
        return _Completed(stdout="req-1\n")

    candidate = _candidate(title="O'Brien's title", intent_description="desc with 'quote'")
    with patch.object(promote.subprocess, "run", side_effect=fake_run):
        req_id = promote.create_requirement(candidate)

    assert req_id is not None
    uuid.UUID(req_id)
    sql = captured["sql"]
    assert "INSERT INTO nebula.requirements" in sql
    assert ":'title'" in sql and ":'description'" in sql and ":'candidate_id'" in sql
    assert "O'Brien" not in sql and "desc with" not in sql
    args = captured["args"]
    assert f"title={candidate['title']}" in args
    assert f"id={req_id}" in args
    assert "acceptance_criteria=" in " ".join(args)


def test_create_requirement_optional_fields_become_empty_psql_variables():
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["sql"] = kwargs["input"]
        return _Completed(stdout="req-2")

    candidate = _candidate(cpf=None, intent_description=None, candidate_tags=None)
    with patch.object(promote.subprocess, "run", side_effect=fake_run):
        assert promote.create_requirement(candidate) is not None

    assert "NULLIF(:'system_id', '')::uuid" in captured["sql"]
    assert "NULLIF(:'acceptance_criteria', '')::jsonb" in captured["sql"]
    joined = " ".join(captured["args"])
    assert "description=" in joined and "acceptance_criteria=" in joined


def test_create_requirement_returns_none_when_psql_fails():
    with patch.object(
        promote.subprocess, "run", return_value=_Completed(returncode=1, stderr="boom")
    ):
        assert promote.create_requirement(_candidate()) is None


def test_acceptance_criteria_carries_the_cpf_and_its_source():
    captured = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        return _Completed(stdout="req-3")

    with patch.object(promote.subprocess, "run", side_effect=fake_run):
        promote.create_requirement(_candidate(cpf=0.82))

    value = next(arg for arg in captured["args"] if str(arg).startswith("acceptance_criteria="))
    payload = json.loads(value.split("=", 1)[1])
    assert payload == {"cpf": 0.82, "source": "candidate_promotion"}