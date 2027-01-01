#!/usr/bin/env python3
"""Guards the contained-environment doctrine and procedure card (titanium gestalt).

Titanium is the Nexus laboratory machine and an independent Nexus instance.
Agents on this host must act only on this host and on this instance's local
services, unless the user explicitly tasks another target. These tests pin
the repo-level doctrine references and the `contained-environment` procedure
card in the tackle seed (source + vendored twin).

No database, no network. Everything is read from this checkout.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, "python"))

SLUG = "contained-environment"
SEED_DIR = os.path.join(REPO, "typescript", "tackle-seeds")
SEED_INDEX = os.path.join(SEED_DIR, "index.ts")
SEED_MANIFEST = os.path.join(SEED_DIR, "seed-manifest.json")
VENDOR_DIR = os.path.join(REPO, "moleculer", "tackle", "vendor", "tackle-seeds")
VENDOR_INDEX = os.path.join(VENDOR_DIR, "index.ts")
VENDOR_MANIFEST = os.path.join(VENDOR_DIR, "seed-manifest.json")
DOCTRINE_DOC = os.path.join(REPO, "docs", "gestalt", "contained-environment.md")
REPO_CLAUDE = os.path.join(REPO, "CLAUDE.md")

CORE_ROLES = {
    "architect",
    "builder",
    "dba",
    "devops",
    "engineer",
    "operator",
    "planner",
    "reviewer",
    "sysadmin",
    "tester",
}


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _manifest() -> dict:
    return json.loads(_read(SEED_MANIFEST))


def _card() -> dict:
    by_slug = {c["slug"]: c for c in _manifest()["cards"]}
    assert SLUG in by_slug, f"{SLUG} missing from the seed manifest"
    return by_slug[SLUG]


def test_manifest_card_count_matches_cards() -> None:
    manifest = _manifest()
    assert manifest["card_count"] == len(manifest["cards"])


def test_card_is_defined_once_in_seed() -> None:
    assert _read(SEED_INDEX).count(f"'{SLUG}'") == 1


def test_card_content_is_complete_and_hash_matches() -> None:
    from nexus_core.wrp.seed_manifest import card_sha256

    card = _card()
    assert card["title"].strip()
    assert card["summary"].strip()
    assert len(card["body_md"]) >= 400
    assert card["tags"]
    assert card["triggers"]
    assert card["roles"]
    expected = card_sha256(
        card["slug"],
        card["title"],
        card["summary"],
        card["body_md"],
        card["tags"],
        card["triggers"],
        card["mcp_tools"],
    )
    assert card["sha256"] == expected


def test_card_states_the_containment_rule_and_local_services() -> None:
    body = _card()["body_md"]
    assert "only on titanium" in body
    assert "Explicit user task" in body
    assert "NEXUS_NO_FLEET_ENV=1" in body
    assert "fleet.env" in body
    assert "docs/gestalt/contained-environment.md" in body
    assert "provisional" in body.lower()
    for endpoint in (
        "http://127.0.0.1:3101",
        "127.0.0.1:55432",
        "127.0.0.1:16379",
        "127.0.0.1:14222",
        "http://127.0.0.1:18092",
    ):
        assert endpoint in body, f"local endpoint missing from card: {endpoint}"
    # seed shadow-substitution caution: never spell schema-qualified names
    assert "tackle.memory" not in body
    assert "tackle.role_memory" not in body


def test_card_is_assigned_to_the_shared_role_set() -> None:
    roles = set(_card()["roles"])
    assert CORE_ROLES <= roles, f"roles missing from containment card: {sorted(CORE_ROLES - roles)}"


def test_doctrine_document_exists_and_repo_contract_points_to_it() -> None:
    assert os.path.exists(DOCTRINE_DOC), "docs/gestalt/contained-environment.md missing"
    doc = _read(DOCTRINE_DOC)
    assert "provisional" in doc.lower()
    assert "gestalt" in doc
    assert "only on titanium" in doc
    assert "NEXUS_NO_FLEET_ENV=1" in doc

    claude = _read(REPO_CLAUDE)
    assert "Contained Environment" in claude
    assert "docs/gestalt/contained-environment.md" in claude
    assert "`contained-environment`" in claude
    assert "NEXUS_NO_FLEET_ENV=1" in claude


@pytest.mark.parametrize(
    "source,twin",
    [
        (SEED_INDEX, VENDOR_INDEX),
        (SEED_MANIFEST, VENDOR_MANIFEST),
    ],
)
def test_vendored_copies_are_byte_identical(source: str, twin: str) -> None:
    assert _read(source).encode() == _read(twin).encode(), (
        f"{os.path.relpath(twin, REPO)} is stale versus {os.path.relpath(source, REPO)}"
    )
