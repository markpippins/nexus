#!/usr/bin/env python3
"""Hermetic unit tests for bin/sync_modelsdev_models.py (v2 + v1) and
deprecation handling in bin/sysadmin_model_chain.py.

Pure stdlib + unittest (runs cleanly under both pytest and unittest).
No live database or network required.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SYNC_PATH = REPO_ROOT / "bin" / "sync_modelsdev_models.py"
CHAIN_PATH = REPO_ROOT / "bin" / "sysadmin_model_chain.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


sync_mod = _load("sync_modelsdev_models", SYNC_PATH)
chain_mod = _load("sysadmin_model_chain_dep_test", CHAIN_PATH)


class FakeCursor:
    """Minimal in-memory fake cursor for testing upsert_models SQL behavior."""

    def __init__(self, models=None, bundles=None, schedulers=None):
        # models: dict[id, dict]
        self.models = dict(models or {})
        # bundles: list[dict]
        self.bundles = list(bundles or [])
        # schedulers: list[dict]
        self.schedulers = list(schedulers or [])
        self.executed: list[tuple[str, tuple]] = []
        self._rows: list[tuple] = []
        self.rowcount = 0

    def execute(self, sql: str, params=()):
        norm = " ".join(sql.split())
        self.executed.append((norm, tuple(params) if params is not None else ()))
        self._rows = []
        self.rowcount = 0

        # 1. Exact reconciliation lookup by (provider_id, harness_id, model_identifier)
        if norm.startswith("SELECT id, model_identifier, lifecycle_status, deprecated_source FROM tackle.models WHERE provider_id = %s AND harness_id = %s AND model_identifier = %s"):
            pid, harn, mid = params
            for row in self.models.values():
                if row["provider_id"] == pid and row["harness_id"] == harn and row["model_identifier"] == mid:
                    self._rows = [(row["id"], row["model_identifier"], row["lifecycle_status"], row["deprecated_source"])]
                    break
            return

        # 2. Fallback lookup by (provider_id, harness_id, LOWER(name))
        if norm.startswith("SELECT id, model_identifier, lifecycle_status, deprecated_source FROM tackle.models WHERE provider_id = %s AND harness_id = %s AND LOWER(name) = LOWER(%s)"):
            pid, harn, name = params
            matches = [
                (r["id"], r["model_identifier"], r["lifecycle_status"], r["deprecated_source"])
                for r in self.models.values()
                if r["provider_id"] == pid and r["harness_id"] == harn and r["name"].lower() == name.lower()
            ]
            self._rows = matches
            return

        # 3. Active non-INTERACTIVE bundles lookup
        if norm.startswith("SELECT id, role, priority, invocation_mode FROM tackle.config_bundle WHERE model_id = %s AND is_active = 1 AND invocation_mode <> 'INTERACTIVE'"):
            (mid,) = params
            self._rows = [
                (b["id"], b["role"], b["priority"], b["invocation_mode"])
                for b in self.bundles
                if b["model_id"] == mid and b["is_active"] == 1 and b["invocation_mode"] != "INTERACTIVE"
            ]
            return

        # 4. Missing-from-snapshot scan
        if norm.startswith("SELECT id, provider_id, model_identifier, name, verified FROM tackle.models WHERE provider_id = ANY(%s) AND harness_id = %s AND lifecycle_status = 'active'"):
            pids, harn = params
            pid_set = set(pids)
            self._rows = sorted(
                [
                    (r["id"], r["provider_id"], r["model_identifier"], r["name"], r["verified"])
                    for r in self.models.values()
                    if r["provider_id"] in pid_set and r["harness_id"] == harn and r["lifecycle_status"] == "active"
                ],
                key=lambda t: (t[1], t[2]),
            )
            return

        # 5. UPDATE tackle.models (deprecate / resurrect / metadata update)
        if norm.startswith("UPDATE tackle.models SET"):
            assert "verified" not in norm.lower(), "sync must NEVER overwrite verified column"
            assert "AND harness_id = %s" in norm, "UPDATE must be guarded by harness_id"
            if "lifecycle_status = 'deprecated'" in norm:
                mid, name, mtype, csrc, meta_json, dep_reason, dep_src, row_id, harn = params
                row = self.models.get(row_id)
                if row and row["harness_id"] == harn:
                    row.update({
                        "model_identifier": mid,
                        "name": name,
                        "model_type": mtype,
                        "catalog_source": csrc,
                        "metadata_json": json.loads(meta_json),
                        "lifecycle_status": "deprecated",
                        "deprecated_at": row.get("deprecated_at") or "NOW",
                        "deprecated_reason": dep_reason,
                        "deprecated_source": dep_src,
                    })
                    self.rowcount = 1
            elif "lifecycle_status = 'active'" in norm:
                mid, name, mtype, csrc, meta_json, row_id, harn = params
                row = self.models.get(row_id)
                if row and row["harness_id"] == harn:
                    row.update({
                        "model_identifier": mid,
                        "name": name,
                        "model_type": mtype,
                        "catalog_source": csrc,
                        "metadata_json": json.loads(meta_json),
                        "lifecycle_status": "active",
                        "deprecated_at": None,
                        "deprecated_reason": None,
                        "deprecated_source": None,
                    })
                    self.rowcount = 1
            else:
                mid, name, mtype, csrc, meta_json, row_id, harn = params
                row = self.models.get(row_id)
                if row and row["harness_id"] == harn:
                    row.update({
                        "model_identifier": mid,
                        "name": name,
                        "model_type": mtype,
                        "catalog_source": csrc,
                        "metadata_json": json.loads(meta_json),
                    })
                    self.rowcount = 1
            return

        # 6. Guarded duplicate DELETE
        if norm.startswith("DELETE FROM tackle.models"):
            assert "NOT EXISTS (SELECT 1 FROM tackle.config_bundle WHERE model_id = %s)" in norm
            assert "NOT EXISTS (SELECT 1 FROM tackle.agent_scheduler WHERE model_id = %s)" in norm
            dup_id, harn, b_id, s_id = params
            referenced = any(b["model_id"] == b_id for b in self.bundles) or any(
                s["model_id"] == s_id for s in self.schedulers
            )
            if not referenced and dup_id in self.models and self.models[dup_id]["harness_id"] == harn:
                del self.models[dup_id]
                self.rowcount = 1
            return

        # 7. INSERT INTO tackle.models
        if norm.startswith("INSERT INTO tackle.models"):
            if "'deprecated'" in norm:
                new_id, name, harn, pid, mid, mtype, csrc, meta_json, dep_reason, dep_src = params
                self.models[new_id] = {
                    "id": new_id,
                    "name": name,
                    "harness_id": harn,
                    "provider_id": pid,
                    "model_identifier": mid,
                    "model_type": mtype,
                    "catalog_source": csrc,
                    "metadata_json": json.loads(meta_json),
                    "lifecycle_status": "deprecated",
                    "deprecated_at": "NOW",
                    "deprecated_reason": dep_reason,
                    "deprecated_source": dep_src,
                    "verified": False,
                }
            else:
                new_id, name, harn, pid, mid, mtype, csrc, meta_json = params
                self.models[new_id] = {
                    "id": new_id,
                    "name": name,
                    "harness_id": harn,
                    "provider_id": pid,
                    "model_identifier": mid,
                    "model_type": mtype,
                    "catalog_source": csrc,
                    "metadata_json": json.loads(meta_json),
                    "lifecycle_status": "active",
                    "deprecated_at": None,
                    "deprecated_reason": None,
                    "deprecated_source": None,
                    "verified": False,
                }
            self.rowcount = 1
            return

        raise AssertionError(f"Unexpected SQL in FakeCursor: {norm}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class TestModelsDevV2AndV1Parsing(unittest.TestCase):
    def test_provider_scope_has_all_nine_cloud_providers(self):
        expected = {
            "nvidia", "openrouter", "mistral", "opencode", "opencode-go",
            "anthropic", "openai", "google", "deepseek",
        }
        self.assertEqual(set(sync_mod.PROVIDER_SCOPE.keys()), expected)

    def test_resolve_default_source_prefers_snapshot_else_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = os.path.join(tmp, "snapshot.txt")
            cache = os.path.join(tmp, "models.json")
            self.assertEqual(sync_mod.resolve_default_source(snap, cache), cache)
            Path(snap).write_text("{}", encoding="utf-8")
            self.assertEqual(sync_mod.resolve_default_source(snap, cache), snap)

    def test_v2_cost_free_and_paid_extraction(self):
        v2_free = {
            "cost": {"text": {"input": {"price": 0, "cache": {"read": 0}}, "output": {"price": 0}}}
        }
        self.assertTrue(sync_mod.is_free(v2_free))
        self.assertEqual(sync_mod.extract_cost(v2_free), {"input": 0, "output": 0, "cache_read": 0})

        v2_paid = {
            "cost": {
                "text": {
                    "input": {"price": 0.15, "cache": {"read": 0.016, "write": 0.2}},
                    "output": {"price": 0.47},
                }
            }
        }
        self.assertFalse(sync_mod.is_free(v2_paid))
        self.assertEqual(
            sync_mod.extract_cost(v2_paid),
            {"input": 0.15, "output": 0.47, "cache_read": 0.016, "cache_write": 0.2},
        )

        v2_image_paid = {
            "type": "image",
            "cost": {"image": {"input": {"unit": "image", "price": 0.003}, "output": {"unit": "image", "price": 0.04}}},
        }
        self.assertFalse(sync_mod.is_free(v2_image_paid))
        self.assertEqual(sync_mod.extract_cost(v2_image_paid), {"image": {"input": 0.003, "output": 0.04}})

        self.assertFalse(sync_mod.is_free({}))

    def test_v1_cost_and_capabilities_compatibility(self):
        v1_paid = {
            "cost": {"input": 0.14, "output": 0.28, "cache_read": 0.028},
            "tool_call": True,
            "reasoning": True,
            "structured_output": True,
            "status": "deprecated",
        }
        self.assertFalse(sync_mod.is_free(v1_paid))
        self.assertEqual(
            sync_mod.extract_cost(v1_paid),
            {"input": 0.14, "output": 0.28, "cache_read": 0.028},
        )
        meta = sync_mod.build_metadata_json(v1_paid)
        self.assertEqual(meta["upstream_status"], "deprecated")
        self.assertFalse(meta["is_free"])
        self.assertEqual(meta["capabilities"]["tools"], {"supported": True})
        self.assertEqual(meta["capabilities"]["reasoning"], {"supported": True})

        v1_free = {"cost": {"input": 0, "output": 0}}
        self.assertTrue(sync_mod.is_free(v1_free))

    def test_build_metadata_json_contains_all_normalized_fields(self):
        v2_entry = {
            "id": "qwen/qwen3.8-flash",
            "type": "chat",
            "name": "Qwen3.8 Flash",
            "family": "qwen-flash",
            "release_date": "2026-08-26",
            "status": "beta",
            "limit": {"context": 1000000, "output": 131072},
            "modalities": {"input": ["text"], "output": ["text"]},
            "capabilities": {"tools": {"supported": True}},
            "cost": {"text": {"input": {"price": 0.15}, "output": {"price": 0.47}}},
            "recommended_api": "chat-completions",
        }
        meta = sync_mod.build_metadata_json(v2_entry)
        self.assertEqual(
            set(meta.keys()),
            {
                "family", "release_date", "upstream_status", "is_free",
                "limit", "cost", "modalities", "capabilities", "recommended_api",
            },
        )
        self.assertEqual(meta["family"], "qwen-flash")
        self.assertEqual(meta["upstream_status"], "beta")
        self.assertEqual(meta["recommended_api"], "chat-completions")
        self.assertEqual(sync_mod.extract_model_type(v2_entry), "chat")


class TestLifecycleTransitionMatrix(unittest.TestCase):
    def test_new_rows(self):
        self.assertEqual(sync_mod.decide_lifecycle_transition(None, None, "active"), "insert_active")
        self.assertEqual(sync_mod.decide_lifecycle_transition(None, None, "beta"), "insert_active")
        self.assertEqual(sync_mod.decide_lifecycle_transition(None, None, "deprecated"), "insert_deprecated")

    def test_active_to_deprecated(self):
        self.assertEqual(sync_mod.decide_lifecycle_transition("active", None, "deprecated"), "deprecate")

    def test_resurrect_only_catalog_sync_never_manual_or_migration_or_probe(self):
        self.assertEqual(sync_mod.decide_lifecycle_transition("deprecated", "catalog_sync", "active"), "resurrect")
        self.assertEqual(sync_mod.decide_lifecycle_transition("deprecated", "catalog_sync", "beta"), "resurrect")
        self.assertEqual(sync_mod.decide_lifecycle_transition("deprecated", "manual", "active"), "keep_deprecated")
        self.assertEqual(sync_mod.decide_lifecycle_transition("deprecated", "probe_404", "active"), "keep_deprecated")
        self.assertEqual(sync_mod.decide_lifecycle_transition("deprecated", "migration", "active"), "keep_deprecated")


class TestUpsertOwnershipAndSafety(unittest.TestCase):
    def test_ownership_protection_deprecation_resurrection_and_missing_report(self):
        initial_models = {
            # Non-opencode harness on prov-google: MUST NEVER BE TOUCHED
            "mod-agy-gemini-carbon-med": {
                "id": "mod-agy-gemini-carbon-med",
                "name": "Gemini 2.5 Flash",  # deliberately collides on name!
                "harness_id": "harn-agy-cli",
                "provider_id": "prov-google",
                "model_identifier": "gemini-2.5-flash",
                "verified": True,
                "lifecycle_status": "active",
                "deprecated_at": None,
                "deprecated_reason": None,
                "deprecated_source": None,
                "catalog_source": "manual",
            },
            # Active opencode model now deprecated upstream -> deprecate & report bundle
            "mod-opencode-glm-5-3-flash-free": {
                "id": "mod-opencode-glm-5-3-flash-free",
                "name": "GLM-5.3 Flash Free",
                "harness_id": "harn-opencode",
                "provider_id": "prov-opencode",
                "model_identifier": "glm-5.3-flash-free",
                "verified": True,
                "lifecycle_status": "active",
                "deprecated_at": None,
                "deprecated_reason": None,
                "deprecated_source": None,
                "catalog_source": "manual",
            },
            # Previously deprecated by catalog_sync, now active upstream -> resurrect
            "mod-opencode-revived": {
                "id": "mod-opencode-revived",
                "name": "Revived",
                "harness_id": "harn-opencode",
                "provider_id": "prov-opencode",
                "model_identifier": "revived",
                "verified": False,
                "lifecycle_status": "deprecated",
                "deprecated_at": "2026-10-01T00:00:00Z",
                "deprecated_reason": "upstream_deprecated",
                "deprecated_source": "catalog_sync",
                "catalog_source": "models.dev",
            },
            # Manually deprecated, active upstream -> MUST STAY DEPRECATED
            "mod-opencode-manual-dep": {
                "id": "mod-opencode-manual-dep",
                "name": "Manual Dep",
                "harness_id": "harn-opencode",
                "provider_id": "prov-opencode",
                "model_identifier": "manual-dep",
                "verified": False,
                "lifecycle_status": "deprecated",
                "deprecated_at": "2026-10-01T00:00:00Z",
                "deprecated_reason": "operator retired",
                "deprecated_source": "manual",
                "catalog_source": "models.dev",
            },
            # Live NVIDIA NIM model absent from snapshot -> NEVER auto-deprecated
            "mod-glm-5-2": {
                "id": "mod-glm-5-2",
                "name": "GLM-5.2",
                "harness_id": "harn-opencode",
                "provider_id": "prov-1783906359513",
                "model_identifier": "z-ai/glm-5.2",
                "verified": True,
                "lifecycle_status": "active",
                "deprecated_at": None,
                "deprecated_reason": None,
                "deprecated_source": None,
                "catalog_source": "manual",
            },
        }
        bundles = [
            {
                "id": "bundle-sysadmin-glm53free",
                "role": "sysadmin",
                "priority": 5,
                "invocation_mode": "CLI",
                "model_id": "mod-opencode-glm-5-3-flash-free",
                "is_active": 1,
            },
            {
                "id": "bundle-interactive-exempt",
                "role": "builder",
                "priority": 0,
                "invocation_mode": "INTERACTIVE",
                "model_id": "mod-opencode-glm-5-3-flash-free",
                "is_active": 1,
            },
        ]
        cur = FakeCursor(initial_models, bundles=bundles)
        registry = {
            "google": {
                "models": {
                    "gemini-2.5-flash": {
                        "name": "Gemini 2.5 Flash",
                        "type": "chat",
                        "cost": {"text": {"input": {"price": 0.1}, "output": {"price": 0.4}}},
                    }
                }
            },
            "opencode": {
                "models": {
                    "glm-5.3-flash-free": {
                        "name": "GLM-5.3 Flash Free",
                        "type": "chat",
                        "status": "deprecated",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                    },
                    "revived": {
                        "name": "Revived",
                        "type": "chat",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                    },
                    "manual-dep": {
                        "name": "Manual Dep",
                        "type": "chat",
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}},
                    },
                    "paid-pro-model": {
                        "name": "Paid Pro Model",
                        "type": "embedding",
                        "cost": {"text": {"input": {"price": 1.0}, "output": {"price": 2.0}}},
                    },
                }
            },
            "nvidia": {"models": {}},
            "mistral": {
                "models": {
                    "codestral-embed": {
                        "name": "Codestral Embed",
                        "type": "embedding",
                        "cost": {"text": {"input": {"price": 0.1}, "output": {"price": 0}}},
                    },
                    "codestral-embed-2505": {
                        "name": "Codestral Embed",
                        "type": "embedding",
                        "cost": {"text": {"input": {"price": 0.1}, "output": {"price": 0}}},
                    },
                }
            },
        }
        scope = {
            k: sync_mod.PROVIDER_SCOPE[k]
            for k in ("google", "opencode", "nvidia", "mistral")
        }

        stats, affected, missing = sync_mod.upsert_models(None, cur, registry, scope, dry_run=False)

        # 1. harn-agy-cli row on prov-google untouched!
        agy = cur.models["mod-agy-gemini-carbon-med"]
        self.assertEqual(agy["harness_id"], "harn-agy-cli")
        self.assertEqual(agy["catalog_source"], "manual")
        self.assertTrue(agy["verified"])
        # New harn-opencode google row created alongside it
        self.assertIn("mod-google-gemini-2-5-flash", cur.models)
        self.assertEqual(cur.models["mod-google-gemini-2-5-flash"]["harness_id"], "harn-opencode")

        # 2. Deprecated opencode model transitioned, verified preserved, non-INTERACTIVE bundle reported
        dep = cur.models["mod-opencode-glm-5-3-flash-free"]
        self.assertEqual(dep["lifecycle_status"], "deprecated")
        self.assertEqual(dep["deprecated_source"], "catalog_sync")
        self.assertEqual(dep["deprecated_reason"], "upstream_deprecated")
        self.assertTrue(dep["verified"])
        self.assertEqual([b["bundle_id"] for b in affected], ["bundle-sysadmin-glm53free"])

        # 3. catalog_sync deprecated row resurrected; manual deprecated row preserved
        self.assertEqual(cur.models["mod-opencode-revived"]["lifecycle_status"], "active")
        self.assertIsNone(cur.models["mod-opencode-revived"]["deprecated_source"])
        self.assertEqual(cur.models["mod-opencode-manual-dep"]["lifecycle_status"], "deprecated")
        self.assertEqual(cur.models["mod-opencode-manual-dep"]["deprecated_source"], "manual")
        self.assertEqual(stats["resurrected"], 1)
        self.assertEqual(stats["kept_manual_deprecated"], 1)

        # 4. Paid non-chat opencode model imported (no longer filtered to free-only!)
        self.assertIn("mod-opencode-paid-pro-model", cur.models)
        self.assertEqual(cur.models["mod-opencode-paid-pro-model"]["model_type"], "embedding")

        # 5. Live NVIDIA model absent from snapshot stayed active & appeared in missing report
        self.assertEqual(cur.models["mod-glm-5-2"]["lifecycle_status"], "active")
        self.assertEqual([m["id"] for m in missing], ["mod-glm-5-2"])

        # 6. Duplicate display names in mistral both exist without clobbering
        self.assertIn("mod-mistral-codestral-embed", cur.models)
        self.assertIn("mod-mistral-codestral-embed-2505", cur.models)


class TestSysadminModelChainDeprecation(unittest.TestCase):
    def test_default_catalog_replaces_deprecated_glm53_flash_free(self):
        self.assertNotIn("opencode/glm-5.3-flash-free", chain_mod.DEFAULT_CATALOG)
        self.assertIn("opencode/big-pickle", chain_mod.DEFAULT_CATALOG)
        self.assertIn("opencode/deepseek-v4.1-flash-free", chain_mod.DEFAULT_CATALOG)

    def test_deprecated_fallbacks_demoted_behind_active_fallbacks(self):
        payload = {
            "role": "sysadmin",
            "model_identifier": "nvidia/nemotron-3.5-super-vl-120b-a12b",
            "provider_id": "prov-1783906359513",
            "provider_name": "Nvidia",
            "provider_type": "openai",
            "fallback_models": [
                # Higher provider rank (nvidia=0), but deprecated via model_status
                {
                    "model_identifier": "nvidia/old-404",
                    "provider_id": "prov-1783906359513",
                    "provider_name": "Nvidia",
                    "provider_type": "openai",
                    "model_status": "deprecated",
                },
                # Deprecated via lifecycle_status
                {
                    "model_identifier": "glm-5.3-flash-free",
                    "provider_id": "prov-opencode",
                    "provider_name": "OpenCode",
                    "provider_type": "opencode",
                    "lifecycle_status": "deprecated",
                },
                # Active fallback (lower provider rank: opencode-go=2)
                {
                    "model_identifier": "glm-5.3-flash",
                    "provider_id": "prov-opencode-go",
                    "provider_name": "OpenCode Go",
                    "provider_type": "opencode",
                    "lifecycle_status": "active",
                },
            ],
        }
        chain = chain_mod.chain_from_payload(payload, catalog=[], max_rungs=6)
        self.assertEqual(
            chain,
            [
                "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",
                "opencode-go/glm-5.3-flash",
                "nvidia/nvidia/old-404",
                "opencode/glm-5.3-flash-free",
            ],
        )


if __name__ == "__main__":
    unittest.main()
