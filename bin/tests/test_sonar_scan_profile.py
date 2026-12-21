"""Resource counters are optional, monotonic and independent of scanner output."""

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "sonar_scan_profile", Path(__file__).resolve().parents[1] / "ci/sonar_scan_profile.py"
)
profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profile)


def test_profile_handles_pressure_missing_and_reset_counters(tmp_path, capsys):
    runner = tmp_path / "actions-runner.service"
    runner.mkdir()
    ollama = tmp_path / "ollama.service"
    ollama.mkdir()
    (runner / "cpu.stat").write_text("usage_usec 1000000\n")
    (runner / "cpu.pressure").write_text("some avg10=1 total=0\nfull avg10=0 total=0\n")
    (runner / "memory.pressure").write_text("some avg10=0 total=900\n")
    (ollama / "cpu.stat").write_text("usage_usec 25\n")

    def scanner():
        yield "first"
        (runner / "cpu.stat").write_text("usage_usec 2250000\n")
        (runner / "cpu.pressure").write_text("some avg10=0 total=100000\nfull avg10=0 total=1\n")
        (runner / "memory.pressure").write_text("some avg10=0 total=500\n")
        (ollama / "cpu.stat").write_text("usage_usec 2000025\n")
        yield "last"

    with patch.object(profile, "runner_group", return_value=runner):
        assert list(profile.profile(scanner())) == ["first", "last"]
    values = json.loads(capsys.readouterr().err.split(": ", 1)[1])
    assert values.pop("elapsed") >= 0
    assert values == {"runner_cpu": 1.25, "cpu_stall": 0.1, "ollama_cpu": 2}


def test_unavailable_stats_do_not_mask_results(tmp_path):
    assert profile.snapshot(None) == {}
    (tmp_path / "cpu.stat").write_text("unexpected")
    assert profile.snapshot(tmp_path) == {}
    with patch.object(profile, "runner_group", return_value=None):
        assert list(profile.profile(["ERROR failure"])) == ["ERROR failure"]


def test_find_runner_service():
    with patch.object(Path, "read_text", return_value="0::/user.slice/runner.service\n"):
        assert profile.runner_group() == Path("/sys/fs/cgroup/user.slice/runner.service")
    for raw in ("0::/../unexpected.service", "0::/", "no unified hierarchy"):
        with patch.object(Path, "read_text", return_value=raw):
            assert profile.runner_group() is None


def test_frequency_is_optional_and_samples_only_language_boundaries(capsys):
    lines = [
        "11:00:01.200 INFO  Sensor Python Sensor [python]",
        "INFO  Sensor Python Sensor [python] (done) | time=13ms",
        "INFO  Sensor CSS Metrics [javascript]",
        "INFO  Sensor TypeScript analysis [javascript]",
    ]
    with patch.object(profile, "peak_mhz", side_effect=[2000, 800, None]):
        assert list(profile.profile(lines)) == lines
    log = capsys.readouterr().err
    assert "Python Sensor start: 2000" in log and "Python Sensor end: 800" in log
    assert log.count("Sonar CPU peak MHz") == 2
