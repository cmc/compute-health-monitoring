from pathlib import Path

import pytest

from thermal.config import load_config
from thermal.parsers import GpuInfo, label_gpus

REPO_ROOT = Path(__file__).resolve().parents[2]
HOSTS_YAML = REPO_ROOT / "config" / "hosts.yaml"


def test_loads_repo_hosts_yaml(monkeypatch):
    monkeypatch.setenv("NTFY_TOKEN", "test-token")

    cfg = load_config(str(HOSTS_YAML))

    assert [h.name for h in cfg.hosts] == ["gpu-01", "gpu-02"]

    gpu1, gpu2 = cfg.hosts
    assert gpu1.ssh_host == "192.0.2.11"
    assert gpu2.ssh_host == "192.0.2.12"
    for host in cfg.hosts:
        assert host.ssh_user == "thermal"
        assert host.ssh_key == "/secrets/collector_ed25519"
        assert host.bmc is None

    assert cfg.poll_interval_s == 15
    assert cfg.retention_days == 30
    assert cfg.db_path == "/data/thermal.db"

    assert [(r.match, r.label) for r in cfg.workload_labels] == [
        (r"(?i)served-model-name\s+llama", "Llama 3.3 70B"),
        (r"(?i)served-model-name\s+mistral-small-24b", "Mistral Small 24B (utility)"),
        (r"(?i)served-model-name\s+qwen", "Qwen2.5 32B"),
    ]
    assert cfg.steady_fans == [r"(?i)pump", r"(?i)usb4", r"(?i)m\.2"]
    assert cfg.thresholds == {}

    assert cfg.notify.dashboard_url == "https://dashboard.example.ts.net:8445"
    assert cfg.notify.ntfy_enabled is True
    assert cfg.notify.ntfy_url == "https://dashboard.example.ts.net:8095"
    assert cfg.notify.ntfy_topic == "thermal"


def test_token_masked_in_repr(monkeypatch):
    monkeypatch.setenv("NTFY_TOKEN", "super-secret-token")

    cfg = load_config(str(HOSTS_YAML))
    text = repr(cfg.notify)

    assert "***" in text
    assert "super-secret-token" not in text


def test_env_overrides_ntfy_url_and_topic(monkeypatch):
    monkeypatch.setenv("NTFY_TOKEN", "test-token")
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example:1234")
    monkeypatch.setenv("NTFY_TOPIC", "other-topic")

    cfg = load_config(str(HOSTS_YAML))

    assert cfg.notify.ntfy_url == "https://ntfy.example:1234"
    assert cfg.notify.ntfy_topic == "other-topic"


def test_empty_token_disables_ntfy(monkeypatch, caplog):
    monkeypatch.delenv("NTFY_TOKEN", raising=False)

    with caplog.at_level("WARNING"):
        cfg = load_config(str(HOSTS_YAML))

    assert cfg.notify.ntfy_enabled is False
    assert cfg.notify.ntfy_token == ""
    assert "NTFY_TOKEN" in caplog.text


def test_utility_model_rule_wins_over_generic_qwen(monkeypatch):
    monkeypatch.setenv("NTFY_TOKEN", "test-token")
    cfg = load_config(str(HOSTS_YAML))
    gpus = [GpuInfo(5, "GPU-5", "Fake GPU")]
    command = (
        "/usr/bin/python3 /usr/local/bin/vllm serve /model "
        "--served-model-name mistral-small-24b --port 5008"
    )
    ps_text = f" 6998  6548 {command}\n"

    labels = label_gpus(gpus, {"GPU-5": [6998]}, ps_text, cfg.workload_labels)

    assert labels == {5: "Mistral Small 24B (utility)"}


def test_empty_config_uses_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("NTFY_TOKEN", raising=False)
    path = tmp_path / "hosts.yaml"
    path.write_text("hosts: []\n")

    cfg = load_config(str(path))

    assert cfg.hosts == []
    assert cfg.workload_labels == []
    assert cfg.steady_fans == []
    assert cfg.poll_interval_s == 15
    assert cfg.retention_days == 30
    assert cfg.db_path == "/data/thermal.db"
    assert cfg.notify.ntfy_enabled is False
