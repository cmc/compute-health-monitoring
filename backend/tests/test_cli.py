"""Tests for the ``thermalctl`` command line."""

from __future__ import annotations

from pathlib import Path

import pytest

from thermal import cli


@pytest.fixture
def example_config(tmp_path: Path) -> Path:
    target = tmp_path / "hosts.yaml"
    target.write_text(cli.example_config_text(), encoding="utf-8")
    return target


def test_shipped_example_matches_the_repo_copy():
    """config/hosts.example.yaml is the documented file; keep it in sync."""
    repo = Path(__file__).resolve().parents[2] / "config" / "hosts.example.yaml"
    assert repo.read_text(encoding="utf-8") == cli.example_config_text()


def test_version(capsys):
    assert cli.main(["version"]) == 0
    assert "thermalctl" in capsys.readouterr().out


def test_validate_accepts_example(example_config):
    assert cli.main(["validate", "-c", str(example_config)]) == 0


def test_validate_reports_missing_file(tmp_path):
    assert cli.main(["validate", "-c", str(tmp_path / "nope.yaml")]) == 1


def test_validate_rejects_duplicate_hosts(example_config, capsys):
    text = example_config.read_text(encoding="utf-8")
    text = text.replace("name: gpu-02", "name: gpu-01")
    example_config.write_text(text, encoding="utf-8")

    assert cli.main(["validate", "-c", str(example_config)]) == 1
    assert "duplicate" in capsys.readouterr().out


def test_validate_rejects_bad_regex(example_config, capsys):
    text = example_config.read_text(encoding="utf-8")
    text = text.replace("steady_fans:\n  - '(?i)pump'", "steady_fans:\n  - '(?i'")
    example_config.write_text(text, encoding="utf-8")

    assert cli.main(["validate", "-c", str(example_config)]) == 1
    assert "not a regex" in capsys.readouterr().out


def test_init_writes_config_and_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("THERMAL_CONFIG", str(tmp_path / "hosts.yaml"))
    target = tmp_path / "hosts.yaml"

    assert cli.main(["init", "-c", str(target)]) == 0
    assert target.is_file()
    env_file = tmp_path / "ntfy.env"
    assert env_file.is_file()
    assert env_file.stat().st_mode & 0o077 == 0

    # Second run without --force keeps the file.
    assert cli.main(["init", "-c", str(target)]) == 1
    assert cli.main(["init", "-c", str(target), "--force"]) == 0
