"""Hermetic unit tests for tackle.inference CLI-only harness fast-skip and
tackle.db role-config shaping.

Verifies that call_llm() immediately skips CLI-only/hosted harnesses
(harn-agy-cli, harn-codex-cli, harn-freebuff) and provider_type='codex'
with a single concise log line and zero retry sleeps, advancing straight
to the next HTTP-capable or opencode rung.
"""

import logging
import os
import sys
import unittest
from unittest.mock import patch

# Ensure nexus/python is on sys.path whether invoked via unittest or pytest.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from tackle import db as tackle_db
from tackle import inference


class TestCliOnlySkipReason(unittest.TestCase):
    """Pure predicate tests for _cli_only_skip_reason()."""

    def test_skips_cli_only_harness_ids(self):
        for harness_id in ("harn-agy-cli", "harn-codex-cli", "harn-codex", "harn-freebuff"):
            reason = inference._cli_only_skip_reason(
                {"harness_id": harness_id, "provider_type": "google"}
            )
            self.assertEqual(reason, f"harness_id={harness_id}")

    def test_skips_codex_provider_type_even_without_harness_id(self):
        reason = inference._cli_only_skip_reason(
            {"harness_id": "", "provider_type": "codex", "harness_name": ""}
        )
        self.assertEqual(reason, "provider_type=codex")

    def test_skips_via_harness_name_or_invocation_semantics(self):
        # Live tackle-srv primary payloads may omit harness_id and carry
        # harness_name / invocation_semantics instead.
        self.assertEqual(
            inference._cli_only_skip_reason(
                {"provider_type": "google", "harness_name": "Agy CLI"}
            ),
            "harness_name=agy cli",
        )
        self.assertEqual(
            inference._cli_only_skip_reason(
                {
                    "provider_type": "google",
                    "harness_name": "Custom",
                    "invocation_semantics": {"binary": "agy"},
                }
            ),
            "binary=agy",
        )
        self.assertEqual(
            inference._cli_only_skip_reason(
                {
                    "provider_type": "openai",
                    "harness_name": "Hosted",
                    "invocation_semantics": '{"execution":{"mode":"hosted","host":"freebuff"}}',
                }
            ),
            "execution=freebuff",
        )

    def test_allows_http_and_opencode_harnesses(self):
        for entry in (
            {
                "harness_id": "harn-gemini",
                "harness_name": "Google Gemini (HTTP API)",
                "provider_type": "google",
                "invocation_semantics": {"binary": None, "execution": {"mode": "direct_http"}},
            },
            {
                "harness_id": "harn-opencode",
                "harness_name": "Opencode CLI",
                "provider_type": "openai",
                "invocation_semantics": {"binary": "opencode"},
            },
            {
                "harness_id": "harn-opencode",
                "harness_name": "Opencode CLI",
                "provider_type": "opencode",
                "invocation_semantics": {"binary": "opencode"},
            },
            {
                "harness_id": "harn-ollama",
                "harness_name": "Ollama Direct",
                "provider_type": "ollama",
                "invocation_semantics": {"binary": "ollama", "execution": {"mode": "direct_http"}},
            },
        ):
            self.assertIsNone(inference._cli_only_skip_reason(entry), msg=entry)


class TestCallLlmCliFastSkip(unittest.TestCase):
    """End-to-end call_llm() dispatch tests with all network/sleep mocked."""

    def test_skips_agy_primary_and_codex_fallback_with_zero_sleep(self):
        primary_cfg = {
            "model_identifier": "gemini-4-neon-high",
            "provider_type": "google",
            "api_key": "",
            "endpoint_url": "https://generativelanguage.googleapis.com",
            "harness_id": "harn-agy-cli",
            "harness_name": "Agy CLI",
            "invocation_semantics": {"binary": "agy"},
        }
        fallbacks = [
            {
                "priority": 1,
                "model_identifier": "gpt-5.6-luna",
                "provider_type": "codex",
                "api_key": "",
                "endpoint_url": "",
                "harness_id": "harn-codex-cli",
                "harness_name": "Codex CLI",
                "invocation_semantics": {"binary": "codex"},
            },
            {
                "priority": 2,
                "model_identifier": "z-ai/glm-5.2",
                "provider_type": "openai",
                "api_key": "nv-fixture-val",
                "endpoint_url": "https://integrate.api.nvidia.com/v1",
                "harness_id": "harn-opencode",
                "harness_name": "Opencode CLI",
                "invocation_semantics": {"binary": "opencode"},
            },
        ]

        with (
            patch.object(inference, "get_role_config", return_value=primary_cfg),
            patch.object(inference, "get_fallback_models", return_value=fallbacks),
            patch.object(inference, "_call_provider", return_value="ok-from-nvidia") as mock_call,
            patch.object(inference.time, "sleep") as mock_sleep,
            self.assertLogs("tackle.inference", level=logging.INFO) as logs,
        ):
            reply = inference.call_llm("hello", role="architect", fallback=True, max_retries=3)

        self.assertEqual(reply, "ok-from-nvidia")
        mock_sleep.assert_not_called()
        # Only rung 2 (Nvidia OpenAI-compatible HTTP) should have been called.
        self.assertEqual(mock_call.call_count, 1)
        args = mock_call.call_args[0]
        self.assertEqual(args[0], "openai")
        self.assertEqual(args[1], "z-ai/glm-5.2")
        self.assertEqual(args[3], "nv-fixture-val")
        self.assertEqual(args[4], "https://integrate.api.nvidia.com/v1")

        # Exactly one concise skip log per skipped CLI-only rung.
        skip_lines = [line for line in logs.output if "Skipping CLI-only" in line]
        self.assertEqual(len(skip_lines), 2, msg=logs.output)
        self.assertTrue(any("harn-agy-cli" in line for line in skip_lines))
        self.assertTrue(any("harn-codex-cli" in line for line in skip_lines))

    def test_skips_agy_primary_when_tackle_srv_omits_harness_id(self):
        primary_cfg = {
            "model_identifier": "gemini-4-carbon-medium",
            "provider_type": "google",
            "api_key": "",
            "endpoint_url": "https://generativelanguage.googleapis.com",
            "harness_id": "",
            "harness_name": "Agy CLI",
            "invocation_semantics": {"binary": "agy"},
        }
        fallbacks = [
            {
                "priority": 2,
                "model_identifier": "deepseek-v4.1-flash-free",
                "provider_type": "opencode",
                "api_key": "",
                "endpoint_url": "",
                "harness_id": "harn-opencode",
                "harness_name": "Opencode CLI",
                "invocation_semantics": {"binary": "opencode"},
            },
        ]

        with (
            patch.object(inference, "get_role_config", return_value=primary_cfg),
            patch.object(inference, "get_fallback_models", return_value=fallbacks),
            patch.object(inference, "_call_provider") as mock_http,
            patch.object(inference, "_call_opencode_cli", return_value="ok-from-opencode") as mock_oc,
            patch.object(inference.time, "sleep") as mock_sleep,
        ):
            reply = inference.call_llm("hello", role="engineer", fallback=True)

        self.assertEqual(reply, "ok-from-opencode")
        mock_http.assert_not_called()
        mock_sleep.assert_not_called()
        mock_oc.assert_called_once()

    def test_skips_freebuff_hosted_primary_and_returns_none_when_fallback_disabled(self):
        primary_cfg = {
            "model_identifier": "z-ai/glm-5.2",
            "provider_type": "openai",
            "api_key": "",
            "endpoint_url": "",
            "harness_id": "harn-freebuff",
            "harness_name": "Freebuff (interactive host)",
            "invocation_semantics": {"binary": None, "execution": {"mode": "hosted", "host": "freebuff"}},
        }

        with (
            patch.object(inference, "get_role_config", return_value=primary_cfg),
            patch.object(inference, "_call_provider") as mock_http,
            patch.object(inference.time, "sleep") as mock_sleep,
        ):
            reply = inference.call_llm("hello", role="leased-builder", fallback=False)

        self.assertIsNone(reply)
        mock_http.assert_not_called()
        mock_sleep.assert_not_called()

    def test_does_not_leak_skipped_primary_credentials_to_different_provider_fallback(self):
        primary_cfg = {
            "model_identifier": "gemini-4-neon-high",
            "provider_type": "google",
            "api_key": "google-fixture-val",
            "endpoint_url": "https://generativelanguage.googleapis.com",
            "harness_id": "harn-agy-cli",
            "harness_name": "Agy CLI",
            "invocation_semantics": {"binary": "agy"},
        }
        fallbacks = [
            {
                "priority": 2,
                "model_identifier": "qwen2.5-coder",
                "provider_type": "ollama",
                "api_key": "",
                "endpoint_url": "http://localhost:11434",
                "harness_id": "harn-ollama",
                "harness_name": "Ollama Direct",
                "invocation_semantics": {"binary": "ollama", "execution": {"mode": "direct_http"}},
            },
        ]

        with (
            patch.object(inference, "get_role_config", return_value=primary_cfg),
            patch.object(inference, "get_fallback_models", return_value=fallbacks),
            patch.object(inference, "_call_provider", return_value="ok-from-ollama") as mock_call,
            patch.object(inference.time, "sleep") as mock_sleep,
        ):
            reply = inference.call_llm("hello", role="engineer", fallback=True)

        self.assertEqual(reply, "ok-from-ollama")
        mock_sleep.assert_not_called()
        self.assertEqual(mock_call.call_args[0][3], "")
        self.assertEqual(mock_call.call_args[0][4], "http://localhost:11434")

    def test_http_gemini_primary_is_not_skipped(self):
        primary_cfg = {
            "model_identifier": "gemini-2.5-flash",
            "provider_type": "google",
            "api_key": "gemini-fixture-val",
            "endpoint_url": "https://generativelanguage.googleapis.com",
            "harness_id": "harn-gemini",
            "harness_name": "Google Gemini (HTTP API)",
            "invocation_semantics": {"binary": None, "execution": {"mode": "direct_http"}},
        }

        with (
            patch.object(inference, "get_role_config", return_value=primary_cfg),
            patch.object(inference, "_call_provider", return_value="ok-from-gemini") as mock_call,
            patch.object(inference.time, "sleep") as mock_sleep,
        ):
            reply = inference.call_llm("hello", role="rover", fallback=False)

        self.assertEqual(reply, "ok-from-gemini")
        mock_call.assert_called_once()
        mock_sleep.assert_not_called()

    def test_call_with_retry_fails_fast_for_unsupported_provider_type(self):
        with (
            patch.object(inference, "_call_provider") as mock_call,
            patch.object(inference.time, "sleep") as mock_sleep,
        ):
            reply = inference._call_with_retry(
                "codex",
                "gpt-5.6-luna",
                [{"role": "user", "content": "hi"}],
                "",
                "",
                0.1,
                256,
                max_retries=3,
            )

        self.assertIsNone(reply)
        mock_call.assert_not_called()
        mock_sleep.assert_not_called()


class TestTackleDbRoleConfigHarnessId(unittest.TestCase):
    """Verify tackle.db.get_role_config preserves harness_id when present."""

    def tearDown(self):
        tackle_db._invalidate_cache()

    def test_get_role_config_preserves_harness_id(self):
        tackle_db._invalidate_cache()
        payload = {
            "model_identifier": "gpt-5.6-luna",
            "provider_id": "prov-codex",
            "provider_name": "Codex",
            "provider_type": "codex",
            "api_key": None,
            "endpoint_url": None,
            "harness_id": "harn-codex-cli",
            "harness_name": "Codex CLI",
            "invocation_semantics": {"binary": "codex"},
            "fallback_models": [],
        }
        with patch.object(tackle_db, "_http_get", return_value=payload):
            cfg = tackle_db.get_role_config("engineer")

        self.assertIsNotNone(cfg)
        self.assertEqual(cfg["harness_id"], "harn-codex-cli")
        self.assertEqual(cfg["harness_name"], "Codex CLI")
        self.assertEqual(cfg["provider_type"], "codex")


if __name__ == "__main__":
    unittest.main()
