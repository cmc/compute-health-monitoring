"""Derive GPU workload labels from compute apps and process command lines."""

from __future__ import annotations

import re

from ..config import LabelRule
from .nvidia import GpuInfo

MAX_ANCESTOR_DEPTH = 10
VLLM_CMD = "vllm serve"
UUID_RE = re.compile(r"^(?:GPU|MIG)-")


def parse_compute_apps(text: str) -> dict[str, list[int]]:
    """Map GPU UUID to the PIDs of the compute apps running on it."""
    apps: dict[str, list[int]] = {}

    for line in text.splitlines():
        columns = [column.strip() for column in line.split(",")]
        if len(columns) < 2:
            continue
        uuid = columns[0]
        if not UUID_RE.match(uuid):
            continue
        try:
            pid = int(columns[1])
        except ValueError:
            continue
        apps.setdefault(uuid, []).append(pid)

    return apps


def _process_map(ps_text: str) -> dict[int, tuple[int, str]]:
    """Build ``pid -> (ppid, args)`` from ``ps -eo pid=,ppid=,args=``."""
    processes: dict[int, tuple[int, str]] = {}

    for line in ps_text.splitlines():
        fields = line.split(None, 2)
        if len(fields) < 3:
            continue
        try:
            pid = int(fields[0])
            ppid = int(fields[1])
        except ValueError:
            continue
        processes[pid] = (ppid, fields[2].strip())

    return processes


def _vllm_command(pid: int, processes: dict[int, tuple[int, str]]) -> str | None:
    """Walk up from ``pid`` to the first ancestor running ``vllm serve``."""
    seen: set[int] = set()
    for _ in range(MAX_ANCESTOR_DEPTH):
        if pid in seen:
            break
        seen.add(pid)
        entry = processes.get(pid)
        if entry is None:
            # The ps capture was filtered, so ancestors may be missing.
            break
        ppid, args = entry
        if VLLM_CMD in args:
            return args
        pid = ppid
    return None


def label_gpus(
    gpus: list[GpuInfo],
    apps: dict[str, list[int]],
    ps_text: str,
    rules: list[LabelRule],
) -> dict[int, str]:
    """Label each GPU with its workload.

    No compute apps at all -> ``Idle``; apps that reach no matching
    ``vllm serve`` command line -> ``Unassigned``.
    """
    processes = _process_map(ps_text)
    labels: dict[int, str] = {}

    for gpu in gpus:
        pids = apps.get(gpu.uuid, [])
        if not pids:
            labels[gpu.index] = "Idle"
            continue

        label = "Unassigned"
        for pid in sorted(pids):
            command = _vllm_command(pid, processes)
            if command is None:
                continue
            for rule in rules:
                if re.search(rule.match, command):
                    label = rule.label
                    break
            if label != "Unassigned":
                break
        labels[gpu.index] = label

    return labels
