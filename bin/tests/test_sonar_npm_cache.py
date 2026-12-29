"""Exercise the runner-local cache exception using the real Sonar step scripts."""

import os
from pathlib import Path
import subprocess

import pytest
import yaml


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/vanadium-sonar.yml"
JOB = yaml.safe_load(WORKFLOW.read_text())["jobs"]["sonar"]
READY = "steps.sonar-preflight.outputs.ready == 'true'"


def step(prefix):
    match, = [s for s in JOB["steps"] if s.get("name", "").startswith(prefix)]
    assert match["if"] == READY
    return match


def run_step(root, prefix, **env):
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step(prefix)["run"]],
        cwd=root, env=dict(os.environ, HOME=str(root), **env),
        text=True, capture_output=True, timeout=10,
    )


def test_local_cache_persists_and_only_main_pushes_use_main(tmp_path):
    select = "Select runner-local npm cache"
    setup = step("Setup Node")
    assert "self-hosted" in JOB["runs-on"]
    assert JOB["steps"].index(step(select)) < JOB["steps"].index(setup)
    assert setup["uses"] == "actions/setup-node@v4"
    assert setup["with"] == {"node-version": "24"}

    def choose(event, ref):
        output = tmp_path / "github-env"
        output.write_text("")
        result = run_step(tmp_path, select, GITHUB_EVENT_NAME=event,
                          GITHUB_REF=ref, GITHUB_ENV=str(output))
        assert result.returncode == 0, result.stderr
        key, path = output.read_text().strip().split("=", 1)
        assert key == "NPM_CONFIG_CACHE"
        assert Path(path).stat().st_mode & 0o777 == 0o700
        return Path(path)

    base = tmp_path / ".cache/nexus-ci/sonar-npm"
    checks = choose("pull_request", "refs/pull/23/merge")
    assert checks == base / "checks"
    (checks / "cached").touch()
    assert choose("workflow_dispatch", "refs/heads/main") == checks
    assert choose("push", "refs/heads/topic") == checks
    assert (checks / "cached").exists()
    main = choose("push", "refs/heads/main")
    assert main == base / "main"
    assert not (main / "cached").exists()


def executable(path, body):
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o700)


@pytest.mark.parametrize("service, label", [
    ("conduit-mcp", "TypeScript"), ("harness-srv", "harness-srv"),
    ("nebula-srv", "nebula-srv"), ("tackle-srv", "tackle-srv"),
    ("tackle-mcp", "tackle-mcp"),
    ("knowledge-srv", "knowledge-srv"), ("knowledge-mcp", "knowledge-mcp"),
])
def test_stale_modules_never_hide_failed_install(tmp_path, service, label):
    (tmp_path / "typescript" / service / "node_modules").mkdir(parents=True)
    executable(tmp_path / "npm", 'echo "$@" > "$HOME/args"\nexit 17')
    result = run_step(tmp_path, f"Generate {label} coverage", PATH=f"{tmp_path}:/usr/bin:/bin")
    assert result.returncode == 17, result.stderr
    args = (tmp_path / "args").read_text().split()
    assert args[0] == "ci" and "--prefer-offline" in args


def test_harness_stops_at_failed_suite(tmp_path):
    tools = tmp_path / "typescript/harness-srv/node_modules/.bin"
    tools.mkdir(parents=True)
    executable(tmp_path / "npm", "exit 0")
    executable(tools / "c8", 'while [[ $1 == --* ]]; do shift; done\nexec "$@"')
    executable(tools / "tsx", 'echo "$1" >> "$HOME/suites"\n[[ $1 != tests/terminal.test.ts ]] || exit 23')
    result = run_step(tmp_path, "Generate harness-srv coverage", PATH=f"{tmp_path}:/usr/bin:/bin")
    assert result.returncode == 23, result.stderr
    assert (tmp_path / "suites").read_text().splitlines() == [
        f"tests/{name}.test.ts" for name in ("child-process", "codex-cli", "agy-cli", "terminal")
    ]
