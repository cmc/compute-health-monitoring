"""Pure parsers for the collector: nvidia-smi, ipmitool and process data."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Reading:
    """One sensor sample produced by a parser."""

    key: str
    kind: str
    label: str
    unit: str
    value: float | None
    gpu_index: int | None = None


from .ipmi import parse_ipmi
from .nvidia import GpuInfo, Unreachable, parse_nvidia_gpus
from .workload import label_gpus, parse_compute_apps

__all__ = [
    "GpuInfo",
    "Reading",
    "Unreachable",
    "label_gpus",
    "parse_compute_apps",
    "parse_ipmi",
    "parse_nvidia_gpus",
]
