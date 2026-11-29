"""Configuration loading for the thermal dashboard."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

import yaml

log = logging.getLogger(__name__)

DEFAULT_DB_PATH = "/data/thermal.db"


@dataclass
class BmcCfg:
    host: str
    user: str
    password_env: str | None = None


@dataclass
class HostCfg:
    name: str
    ssh_host: str
    ssh_user: str
    ssh_key: str
    bmc: BmcCfg | None = None


@dataclass
class LabelRule:
    match: str
    label: str


@dataclass
class NotifyCfg:
    dashboard_url: str
    ntfy_enabled: bool
    ntfy_url: str
    ntfy_topic: str
    ntfy_token: str

    def __repr__(self) -> str:
        return (
            "NotifyCfg("
            f"dashboard_url={self.dashboard_url!r}, "
            f"ntfy_enabled={self.ntfy_enabled!r}, "
            f"ntfy_url={self.ntfy_url!r}, "
            f"ntfy_topic={self.ntfy_topic!r}, "
            "ntfy_token='***')"
        )


@dataclass
class Config:
    poll_interval_s: int = 15
    retention_days: int = 30
    hosts: list[HostCfg] = field(default_factory=list)
    workload_labels: list[LabelRule] = field(default_factory=list)
    steady_fans: list[str] = field(default_factory=list)
    thresholds: dict = field(default_factory=dict)
    notify: NotifyCfg = field(
        default_factory=lambda: NotifyCfg("", False, "", "", "")
    )
    db_path: str = DEFAULT_DB_PATH


def _env_override(name: str, default: str) -> str:
    """Return the environment value when set, even when it is empty."""
    value = os.environ.get(name)
    return default if value is None else value


def _mapping(value: Any, what: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be a mapping")
    return value


def _parse_bmc(value: Any, host_name: str) -> BmcCfg | None:
    if value is None:
        return None
    doc = _mapping(value, f"hosts[{host_name!r}].bmc")
    return BmcCfg(
        host=str(doc["host"]),
        user=str(doc["user"]),
        password_env=doc.get("password_env"),
    )


def _parse_host(value: Any) -> HostCfg:
    doc = _mapping(value, "hosts entry")
    name = str(doc["name"])
    ssh = _mapping(doc.get("ssh"), f"hosts[{name!r}].ssh")
    return HostCfg(
        name=name,
        ssh_host=str(ssh["host"]),
        ssh_user=str(ssh["user"]),
        ssh_key=str(ssh["key"]),
        bmc=_parse_bmc(doc.get("bmc"), name),
    )


def _parse_labels(value: Any) -> list[LabelRule]:
    rules = []
    for entry in value or []:
        doc = _mapping(entry, "workload_labels entry")
        rules.append(LabelRule(match=str(doc["match"]), label=str(doc["label"])))
    return rules


def _parse_notify(value: Any) -> NotifyCfg:
    doc = _mapping(value, "notify")
    ntfy = _mapping(doc.get("ntfy"), "notify.ntfy")

    ntfy_url = _env_override("NTFY_URL", str(ntfy.get("server", "")))
    ntfy_topic = _env_override("NTFY_TOPIC", str(ntfy.get("topic", "")))
    ntfy_token = os.environ.get("NTFY_TOKEN", "")

    ntfy_enabled = bool(ntfy.get("enabled", True))
    if not ntfy_token:
        ntfy_enabled = False
        log.warning("NTFY_TOKEN is empty; ntfy push notifications are disabled")

    return NotifyCfg(
        dashboard_url=str(doc.get("dashboard_url", "")),
        ntfy_enabled=ntfy_enabled,
        ntfy_url=ntfy_url,
        ntfy_topic=ntfy_topic,
        ntfy_token=ntfy_token,
    )


def load_config(path: str) -> Config:
    """Load ``hosts.yaml`` and apply environment overrides.

    ``NTFY_URL`` and ``NTFY_TOPIC`` override the YAML values. The ntfy token
    comes only from ``NTFY_TOKEN``; when it is empty, push notifications are
    disabled at runtime instead of failing the load.
    """
    with open(path, encoding="utf-8") as fh:
        data = _mapping(yaml.safe_load(fh), "config")

    return Config(
        poll_interval_s=int(data.get("poll_interval_s", 15)),
        retention_days=int(data.get("retention_days", 30)),
        hosts=[_parse_host(entry) for entry in data.get("hosts") or []],
        workload_labels=_parse_labels(data.get("workload_labels")),
        steady_fans=[str(pattern) for pattern in data.get("steady_fans") or []],
        thresholds=dict(data.get("thresholds") or {}),
        notify=_parse_notify(data.get("notify")),
        db_path=str(data.get("db_path", DEFAULT_DB_PATH)),
    )
