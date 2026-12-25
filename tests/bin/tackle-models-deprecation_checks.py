#!/usr/bin/env python3
"""Stdlib-only contract checks for V245 tackle.models deprecation,
bin/sync_modelsdev_models.py v2 sync, and bin/sysadmin_model_chain.py.

Runs as part of `python3 tests/run_all.py bin` without any third-party imports
or live database dependency.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys

NEXUS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
V245_PATH = os.path.join(NEXUS_ROOT, "sql", "V245__tackle_models_deprecation.sql")
SYNC_PATH = os.path.join(NEXUS_ROOT, "bin", "sync_modelsdev_models.py")
CHAIN_PATH = os.path.join(NEXUS_ROOT, "bin", "sysadmin_model_chain.py")


def _load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _strip_dollar_quotes(text: str) -> str:
    return re.sub(r"\$(\w*)\$.*?\$\1\$", " /* dollar */ ", text, flags=re.DOTALL)


def check_v245_sql_contract():
    if not os.path.isfile(V245_PATH):
        return f"missing migration file: {V245_PATH}"
    sql = open(V245_PATH, "r", encoding="utf-8").read()

    stripped = _strip_dollar_quotes(sql)
    begins = len(re.findall(r"^\s*BEGIN\s*;\s*$", stripped, re.MULTILINE | re.IGNORECASE))
    commits = len(re.findall(r"^\s*COMMIT\s*;\s*$", stripped, re.MULTILINE | re.IGNORECASE))
    if begins < 1 or begins != commits:
        return f"unbalanced transaction markers: BEGIN={begins} COMMIT={commits}"

    if "SET LOCAL lock_timeout = '5s';" not in sql:
        return "missing SET LOCAL lock_timeout = '5s';"

    stripped_no_comments = re.sub(r"--[^\n]*", "", stripped)
    if re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY", stripped_no_comments, re.IGNORECASE):
        return "V245 must NOT use CREATE INDEX CONCURRENTLY (breaks transactional replay)"

    required_tokens = [
        "lifecycle_status",
        "deprecated_at",
        "deprecated_reason",
        "deprecated_source",
        "replacement_model_id",
        "model_type",
        "catalog_source",
        "metadata_json",
        "models_lifecycle_status_check",
        "models_deprecation_consistency_check",
        "models_deprecated_source_check",
        "models_replacement_not_self_check",
        "fk_models_replacement_model",
        "idx_models_active_provider_identifier",
        "idx_models_deprecated_at",
        "idx_models_model_type",
        "tackle.config_bundle_verified_gate()",
        "NEW.invocation_mode = 'INTERACTIVE'",
        "m.lifecycle_status = 'active'",
        "m.deprecated_at IS NULL",
        "tackle.models_deprecation_cascade_bundles()",
        "trg_models_deprecation_cascade",
        "DEPRECATE_CASCADE",
        "tackle.fn_registry_audit_log",
        "tackle.models_prevent_referenced_delete()",
        "trg_models_prevent_referenced_delete",
        "foreign_key_violation",
        "tackle.agent_scheduler",
        "resolution.migration_ledger",
        "V245__tackle_models_deprecation",
    ]
    missing = [tok for tok in required_tokens if tok not in sql]
    if missing:
        return f"V245 SQL missing required tokens: {missing}"
    return None


def check_sync_script_contract():
    sync_mod = _load("sync_modelsdev_models_check", SYNC_PATH)
    expected_providers = {
        "nvidia", "openrouter", "mistral", "opencode", "opencode-go",
        "anthropic", "openai", "google", "deepseek",
    }
    if set(sync_mod.PROVIDER_SCOPE.keys()) != expected_providers:
        return f"PROVIDER_SCOPE mismatch: {set(sync_mod.PROVIDER_SCOPE.keys())}"

    if not sync_mod.is_free({"cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}}}):
        return "v2 free model detection failed"
    if sync_mod.is_free({"cost": {"text": {"input": {"price": 0.1}, "output": {"price": 0.2}}}}):
        return "v2 paid model misclassified as free"
    if not sync_mod.is_free({"cost": {"input": 0, "output": 0}}):
        return "v1 free model detection failed"
    if sync_mod.is_free({"cost": {"input": 0.5, "output": 1.0}}):
        return "v1 paid model misclassified as free"

    if sync_mod.decide_lifecycle_transition("deprecated", "manual", "active") != "keep_deprecated":
        return "manual deprecation must never be resurrected"
    if sync_mod.decide_lifecycle_transition("deprecated", "catalog_sync", "active") != "resurrect":
        return "catalog_sync deprecation must resurrect when upstream returns active"

    src = open(SYNC_PATH, "r", encoding="utf-8").read()
    for guard in (
        "AND harness_id = %s",
        "NOT EXISTS (SELECT 1 FROM tackle.config_bundle WHERE model_id = %s)",
        "NOT EXISTS (SELECT 1 FROM tackle.agent_scheduler WHERE model_id = %s)",
        "[affected-active-bundles]",
        "[missing-from-snapshot]",
    ):
        if guard not in src:
            return f"sync_modelsdev_models.py missing safety/reporting guard: {guard}"
    return None


def check_sysadmin_chain_contract():
    chain_mod = _load("sysadmin_model_chain_check", CHAIN_PATH)
    if "opencode/glm-5.3-flash-free" in chain_mod.DEFAULT_CATALOG:
        return "DEFAULT_CATALOG still contains deprecated opencode/glm-5.3-flash-free"

    payload = {
        "model_identifier": "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "provider_id": "prov-1783906359513",
        "provider_name": "Nvidia",
        "provider_type": "openai",
        "fallback_models": [
            {
                "model_identifier": "nvidia/dead-404",
                "provider_id": "prov-1783906359513",
                "provider_name": "Nvidia",
                "provider_type": "openai",
                "model_status": "deprecated",
            },
            {
                "model_identifier": "glm-5.3-flash-free",
                "provider_id": "prov-opencode",
                "provider_name": "OpenCode",
                "provider_type": "opencode",
                "lifecycle_status": "deprecated",
            },
            {
                "model_identifier": "big-pickle",
                "provider_id": "prov-opencode",
                "provider_name": "OpenCode",
                "provider_type": "opencode",
                "lifecycle_status": "active",
            },
        ],
    }
    chain = chain_mod.chain_from_payload(payload, catalog=[], max_rungs=6)
    expected = [
        "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",
        "opencode/big-pickle",
        "nvidia/nvidia/dead-404",
        "opencode/glm-5.3-flash-free",
    ]
    if chain != expected:
        return f"deprecated fallback demotion failed: got {chain}, expected {expected}"
    return None


def run():
    cases = [
        ("V245 SQL migration contract", check_v245_sql_contract),
        ("sync_modelsdev_models.py v2 contract", check_sync_script_contract),
        ("sysadmin_model_chain.py deprecation contract", check_sysadmin_chain_contract),
    ]
    passed = failed = 0
    for name, fn in cases:
        try:
            problem = fn()
        except Exception as exc:  # noqa: BLE001
            problem = f"raised {type(exc).__name__}: {exc}"
        if problem:
            failed += 1
            print(f"  FAIL {name}: {problem}")
        else:
            passed += 1
            print(f"  PASS {name}")
    return passed, failed, 0


if __name__ == "__main__":
    p, f, s = run()
    print(f"\n  TOTAL: {p} passed, {f} failed, {s} skipped")
    raise SystemExit(0 if f == 0 else 1)
