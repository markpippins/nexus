#!/usr/bin/env python3
"""Hermetic static validation checks for docker/pgbouncer and iridium PG cutover runbook.

No Docker, PostgreSQL, or network connections are used.
Verifies:
  - docker/pgbouncer/docker-compose.yml parses cleanly, pins edoburu/pgbouncer,
    uses restart: unless-stopped, binds 127.0.0.1:5432 by default, targets
    192.168.1.207:5432 by default, explicitly defaults POOL_MODE to session,
    configures pooling caps + scram-sha-256 auth + pg_isready healthcheck, and
    contains no hardcoded real passwords.
  - docker/pgbouncer/.env.example contains safe non-secret defaults matching
    192.168.1.207, session pool mode, and placeholder DB_PASSWORD=CHANGE_ME.
  - docker/pgbouncer/pgbouncer.ini.template exists with session pool mode and
    no hardcoded passwords.
  - docker/pgbouncer/README.md documents session mode, LISTEN/NOTIFY +
    transaction-mode caveat, titanium/cesium deployment, and SHOW POOLS.
  - docs/runbook-iridium-pg-cutover.md covers Phases 0-4, rollback paths, and
    references bin/pg-delta-sync.py, docker/pgbouncer, legacy-wind,
    legacy-harness, pg_basebackup, harn-agy-cli, and harn-codex-cli.

Usage:
    python3 tests/bin/pgbouncer-config_checks.py
    python3 tests/run_all.py bin
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple


def _strip_yaml_comment(value: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(value):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or value[idx - 1].isspace()):
            return value[:idx].rstrip()
    return value.rstrip()


def _parse_yaml_scalar(raw: str) -> Any:
    val = _strip_yaml_comment(raw).strip()
    if not val:
        return ""
    if val.startswith("[") and val.endswith("]"):
        return json.loads(val)
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            return json.loads(val)
        return val[1:-1].replace("''", "'")
    if val in ("true", "True", "TRUE"):
        return True
    if val in ("false", "False", "FALSE"):
        return False
    if val in ("null", "Null", "NULL", "~"):
        return None
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    return val


def _load_simple_yaml(text: str) -> Dict[str, Any]:
    """Stdlib-only YAML subset loader for docker-compose.yml validation.

    Supports indented mappings, block lists (`- item`), inline JSON flow lists,
    quoted/unquoted scalars (including `${VAR:-default}`), and `#` comments.
    """
    lines: List[Tuple[int, int, str]] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        if "\t" in raw[: len(raw) - len(raw.lstrip(" \t"))]:
            raise ValueError(f"tabs not allowed in YAML indentation (line {lineno})")
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((lineno, indent, stripped))

    def parse_block(idx: int, min_indent: int) -> Tuple[Any, int]:
        if idx >= len(lines):
            return {}, idx
        _, first_indent, first_text = lines[idx]
        if first_indent < min_indent:
            return {}, idx
        if first_text.startswith("- ") or first_text == "-":
            items: List[Any] = []
            while idx < len(lines) and lines[idx][1] == first_indent:
                lineno, _, content = lines[idx]
                if not (content.startswith("- ") or content == "-"):
                    break
                rest = content[2:].strip() if content.startswith("- ") else ""
                idx += 1
                if rest:
                    items.append(_parse_yaml_scalar(rest))
                else:
                    child, idx = parse_block(idx, first_indent + 1)
                    items.append(child)
            return items, idx

        mapping: Dict[str, Any] = {}
        while idx < len(lines) and lines[idx][1] == first_indent:
            lineno, _, content = lines[idx]
            match = re.match(r"^([^:\s][^:]*?):(?:\s+(.*)|\s*)$", content)
            if not match:
                raise ValueError(f"invalid YAML mapping line {lineno}: {content!r}")
            key = match.group(1).strip()
            val_part = _strip_yaml_comment(match.group(2) or "").strip()
            idx += 1
            if val_part:
                mapping[key] = _parse_yaml_scalar(val_part)
            elif idx < len(lines) and lines[idx][1] > first_indent:
                child, idx = parse_block(idx, first_indent + 1)
                mapping[key] = child
            else:
                mapping[key] = None
        return mapping, idx

    result, next_idx = parse_block(0, 0)
    if next_idx != len(lines):
        lineno, _, content = lines[next_idx]
        raise ValueError(f"unexpected YAML indentation at line {lineno}: {content!r}")
    if not isinstance(result, dict):
        raise ValueError(f"expected YAML root mapping, got {type(result).__name__}")
    return result

NEXUS_ROOT = Path(__file__).resolve().parent.parent.parent
PGBOUNCER_DIR = NEXUS_ROOT / "docker" / "pgbouncer"
COMPOSE_PATH = PGBOUNCER_DIR / "docker-compose.yml"
ENV_EXAMPLE_PATH = PGBOUNCER_DIR / ".env.example"
INI_TEMPLATE_PATH = PGBOUNCER_DIR / "pgbouncer.ini.template"
README_PATH = PGBOUNCER_DIR / "README.md"
RUNBOOK_PATH = NEXUS_ROOT / "docs" / "runbook-iridium-pg-cutover.md"

SAFE_PASSWORD_PLACEHOLDERS = {
    "CHANGE_ME",
    "CHANGEME",
    "YOUR_PASSWORD_HERE",
    "<CHANGE_ME>",
    "REPLACE_ME",
}

FORBIDDEN_SECRET_PATTERNS = (
    re.compile(r"(?i)\bpgpass\b"),
    re.compile(r"postgres(?:ql)?://[^/\s:]+:(?!CHANGE_ME\b|<)[^@\s]+@"),
)


def _parse_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line, f"{path}:{lineno} missing '=': {raw!r}"
        key, val = line.split("=", 1)
        key = key.strip()
        assert re.match(r"^[A-Z][A-Z0-9_]*$", key), f"invalid env key {key!r} at {path}:{lineno}"
        values[key] = val.strip()
    return values


def _normalize_env_mapping(env_block) -> Dict[str, str]:
    if isinstance(env_block, dict):
        return {str(k): str(v) for k, v in env_block.items()}
    if isinstance(env_block, list):
        out: Dict[str, str] = {}
        for item in env_block:
            assert "=" in str(item), f"unexpected env item without '=': {item!r}"
            k, v = str(item).split("=", 1)
            out[k] = v
        return out
    raise AssertionError(f"unsupported compose environment shape: {type(env_block)}")


def run() -> Tuple[int, int, int]:
    passed = 0
    failed = 0
    skipped = 0

    def check(name: str, fn) -> None:
        nonlocal passed, failed
        try:
            fn()
            print(f"  [PASS] {name}")
            passed += 1
        except Exception as exc:
            print(f"  [FAIL] {name}: {exc}")
            failed += 1

    def test_compose_structure_and_defaults() -> None:
        assert COMPOSE_PATH.is_file(), f"missing {COMPOSE_PATH}"
        data = _load_simple_yaml(COMPOSE_PATH.read_text(encoding="utf-8"))
        assert isinstance(data, dict), "compose root must be a mapping"
        services = data.get("services")
        assert isinstance(services, dict) and "pgbouncer" in services, "missing services.pgbouncer"

        svc = services["pgbouncer"]
        image = str(svc.get("image", ""))
        assert image.startswith("edoburu/pgbouncer:"), f"expected edoburu/pgbouncer image, got {image!r}"
        assert svc.get("restart") == "unless-stopped", f"expected restart: unless-stopped, got {svc.get('restart')!r}"

        ports = [str(p) for p in (svc.get("ports") or [])]
        assert any(
            "127.0.0.1" in p and "5432" in p and p.endswith(":5432") for p in ports
        ), f"expected loopback 5432:5432 port mapping, got {ports!r}"

        env = _normalize_env_mapping(svc.get("environment"))
        assert "192.168.1.207" in env.get("DB_HOST", ""), f"DB_HOST must default to 192.168.1.207, got {env.get('DB_HOST')!r}"
        assert "5432" in env.get("DB_PORT", ""), f"DB_PORT must default to 5432, got {env.get('DB_PORT')!r}"
        assert "nexus" in env.get("DB_NAME", ""), f"DB_NAME must default to nexus, got {env.get('DB_NAME')!r}"

        pool_mode = env.get("POOL_MODE", "")
        assert re.search(r":-session\}", pool_mode) or pool_mode == "session", (
            f"POOL_MODE must explicitly default to session, got {pool_mode!r}"
        )
        assert "transaction" not in pool_mode.lower(), f"POOL_MODE must not default to transaction: {pool_mode!r}"

        assert "scram-sha-256" in env.get("AUTH_TYPE", ""), f"AUTH_TYPE must default to scram-sha-256, got {env.get('AUTH_TYPE')!r}"
        for cap_key, expected_default in (
            ("MAX_CLIENT_CONN", "400"),
            ("DEFAULT_POOL_SIZE", "60"),
            ("RESERVE_POOL_SIZE", "20"),
            ("SERVER_IDLE_TIMEOUT", "300"),
        ):
            val = env.get(cap_key, "")
            assert expected_default in val, f"{cap_key} should default to {expected_default}, got {val!r}"

        # DB_PASSWORD must be referenced via env var without a literal password default
        db_pass = env.get("DB_PASSWORD", "")
        assert db_pass.startswith("${DB_PASSWORD"), f"DB_PASSWORD must come from env substitution, got {db_pass!r}"
        assert ":-" not in db_pass, f"DB_PASSWORD must not embed a fallback literal password: {db_pass!r}"

    def test_compose_healthcheck() -> None:
        data = _load_simple_yaml(COMPOSE_PATH.read_text(encoding="utf-8"))
        hc = data["services"]["pgbouncer"].get("healthcheck")
        assert isinstance(hc, dict), "missing healthcheck block on pgbouncer service"
        test_cmd = hc.get("test")
        if isinstance(test_cmd, list):
            joined = " ".join(str(x) for x in test_cmd)
        else:
            joined = str(test_cmd or "")
        assert "pg_isready" in joined, f"healthcheck must invoke pg_isready, got {test_cmd!r}"

    def test_env_example_and_no_secrets() -> None:
        assert ENV_EXAMPLE_PATH.is_file(), f"missing {ENV_EXAMPLE_PATH}"
        env = _parse_env_file(ENV_EXAMPLE_PATH)
        assert env.get("PG_PRIMARY_HOST") == "192.168.1.207", f"unexpected PG_PRIMARY_HOST: {env.get('PG_PRIMARY_HOST')!r}"
        assert env.get("PG_PRIMARY_PORT") == "5432", f"unexpected PG_PRIMARY_PORT: {env.get('PG_PRIMARY_PORT')!r}"
        assert env.get("DB_USER") == "pguser", f"unexpected DB_USER: {env.get('DB_USER')!r}"
        assert env.get("DB_NAME") == "nexus", f"unexpected DB_NAME: {env.get('DB_NAME')!r}"
        assert env.get("PGBOUNCER_POOL_MODE") == "session", f"unexpected PGBOUNCER_POOL_MODE: {env.get('PGBOUNCER_POOL_MODE')!r}"

        pw = env.get("DB_PASSWORD", "")
        assert pw.upper() in SAFE_PASSWORD_PLACEHOLDERS, (
            f"DB_PASSWORD in .env.example must be a non-secret placeholder (e.g. CHANGE_ME), got {pw!r}"
        )

        # Verify no forbidden real/default passwords across all docker/pgbouncer files
        for path in (COMPOSE_PATH, ENV_EXAMPLE_PATH, INI_TEMPLATE_PATH, README_PATH):
            text = path.read_text(encoding="utf-8")
            for pat in FORBIDDEN_SECRET_PATTERNS:
                m = pat.search(text)
                assert m is None, f"forbidden credential pattern {pat.pattern!r} matched in {path}: {m.group(0)!r}"

    def test_ini_template_and_readme() -> None:
        assert INI_TEMPLATE_PATH.is_file(), f"missing {INI_TEMPLATE_PATH}"
        ini_text = INI_TEMPLATE_PATH.read_text(encoding="utf-8")
        assert "192.168.1.207" in ini_text, "pgbouncer.ini.template should default host to 192.168.1.207"
        assert re.search(r"pool_mode\s*=\s*.*session", ini_text), "pgbouncer.ini.template must set session pool_mode"
        assert "scram-sha-256" in ini_text, "pgbouncer.ini.template must set scram-sha-256"

        assert README_PATH.is_file(), f"missing {README_PATH}"
        readme_text = README_PATH.read_text(encoding="utf-8")
        for token in (
            "session",
            "transaction",
            "LISTEN",
            "NOTIFY",
            "titanium",
            "cesium",
            "SHOW POOLS;",
            "192.168.1.207",
        ):
            assert token in readme_text, f"README.md missing expected guidance token {token!r}"

    def test_runbook_completeness() -> None:
        assert RUNBOOK_PATH.is_file(), f"missing {RUNBOOK_PATH}"
        text = RUNBOOK_PATH.read_text(encoding="utf-8")
        required_tokens = (
            "## Phase 0",
            "## Phase 1",
            "## Phase 2",
            "## Phase 3",
            "## Phase 4",
            "192.168.1.207",
            "192.168.1.71",
            "vcgencmd get_throttled",
            "0x50005",
            "pg-backup-to-vanadium.timer",
            "pg-escape-hatch.timer",
            "bin/pg-delta-sync.py",
            "--dry-run",
            "--rehearse",
            "--apply",
            "skipped_tables",
            "docker/pgbouncer",
            "legacy-wind",
            "legacy-harness",
            "runMigrations",
            "pg_basebackup",
            "5433",
            "harn-agy-cli",
            "harn-codex-cli",
            "harn-opencode",
            "POST /config/ai/verify",
            "mod-agy-gemini-",
            "mod-codex-luna",
            "Rollback",
        )
        missing = [tok for tok in required_tokens if tok not in text]
        assert not missing, f"runbook missing required tokens: {missing}"

    check("docker-compose.yml structure, session pool mode & defaults", test_compose_structure_and_defaults)
    check("docker-compose.yml pg_isready healthcheck", test_compose_healthcheck)
    check(".env.example defaults & no hardcoded credentials", test_env_example_and_no_secrets)
    check("pgbouncer.ini.template & README.md documentation", test_ini_template_and_readme)
    check("docs/runbook-iridium-pg-cutover.md phases & references", test_runbook_completeness)

    return passed, failed, skipped


if __name__ == "__main__":
    p, f, s = run()
    print(f"\npgbouncer-config_checks: {p} passed, {f} failed, {s} skipped")
    sys.exit(1 if f else 0)
