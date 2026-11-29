"""Parse ``nvidia-smi --query-gpu`` CSV output.

The collector's query is the extended (v2) layout: 19 columns with the
P-state, slowdown threshold, power limit and PCIe link beside the original
temperatures, fan, power and utilisation. Only rows with exactly that many
columns are accepted; anything else is skipped.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from . import Reading

log = logging.getLogger(__name__)

# ``nvidia-smi`` prints this line when a card has fallen off the bus; the rest
# of the CSV is still valid.
UNABLE_RE = re.compile(
    r"Unable to determine the device handle for GPU(\d+): "
    r"([0-9a-fA-F:]*\.[0-9a-fA-F]+)"
)

MISSING_VALUES = {
    "",
    "n/a",
    "[n/a]",
    "na",
    "[not supported]",
    "not supported",
}

# The single source of truth for the collector's ``--query-gpu`` string and
# this parser's column order. ``collector.SSH_COMMAND`` joins this tuple.
V2_QUERY_FIELDS = (
    "index",
    "uuid",
    "name",
    "pstate",
    "temperature.gpu",
    "temperature.gpu.tlimit",
    "temperature.memory",
    "fan.speed",
    "power.draw",
    "power.limit",
    "utilization.gpu",
    "utilization.memory",
    "memory.used",
    "memory.total",
    "clocks.sm",
    "clocks.max.sm",
    "clocks_event_reasons.active",
    "pcie.link.gen.current",
    "pcie.link.width.current",
)

V2_COLUMNS = len(V2_QUERY_FIELDS)


def _col(field: str) -> int:
    """Column index of a query field, derived from ``V2_QUERY_FIELDS``."""
    return V2_QUERY_FIELDS.index(field)


# Column index, key suffix, kind, unit, label word for each reading.
V2_READING_FIELDS = (
    (_col("temperature.gpu"), "core", "gpu_core", "°C", "core"),
    (_col("temperature.gpu.tlimit"), "tlimit", "gpu_tlimit", "°C", "to slowdown"),
    (_col("temperature.memory"), "memjct", "gpu_memjct", "°C", "memjct"),
    (_col("fan.speed"), "fan_pct", "gpu_fan_pct", "%", "fan"),
    (_col("power.draw"), "power", "gpu_power", "W", "power"),
    (_col("utilization.gpu"), "util", "gpu_util", "%", "util"),
    (_col("utilization.memory"), "mem_util", "gpu_mem_util", "%", "mem util"),
    (_col("memory.used"), "vram_used", "gpu_vram", "MiB", "VRAM used"),
    (_col("clocks.sm"), "sm_clock", "gpu_sm_clock", "MHz", "SM clock"),
)

# ``clocks_event_reasons.active`` bits we surface, in label order. 0x1 (Gpu
# Idle) and every other reason are ignored.
THROTTLE_REASONS = (
    (0x4, "PWR CAP"),
    (0x8, "HW SLOWDOWN"),
    (0x20, "SW THERMAL"),
    (0x40, "HW THERMAL"),
    (0x80, "PWR BRAKE"),
)


@dataclass(frozen=True)
class GpuInfo:
    index: int
    uuid: str | None
    name: str
    pstate: str | None = None
    power_limit_w: float | None = None
    vram_total_mib: float | None = None
    sm_clock_max_mhz: float | None = None
    throttle_mask: int | None = None
    pcie_gen: int | None = None
    pcie_width: int | None = None


@dataclass(frozen=True)
class Unreachable:
    index: int
    bus_id: str


def decode_throttle(mask: int) -> list[str]:
    """Human labels for the slowdown reasons set in ``mask``."""
    return [name for bit, name in THROTTLE_REASONS if int(mask) & bit]


def _number(text: str) -> float | None:
    text = text.strip()
    if text.lower() in MISSING_VALUES:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _text(text: str) -> str | None:
    text = text.strip()
    return None if text.lower() in MISSING_VALUES else text


def _integer(text: str, base: int = 10) -> int | None:
    text = text.strip()
    if text.lower() in MISSING_VALUES:
        return None
    try:
        return int(text, base)
    except ValueError:
        return None


def _throttle_mask(text: str) -> int | None:
    """``nvidia-smi`` prints hex; fall back to a plain decimal int."""
    value = _integer(text, 16)
    return value if value is not None else _integer(text, 10)


PCIE_WIDTHS = frozenset({1, 2, 4, 8, 16, 32})
PCIE_GENS = range(1, 7)
PSTATE_RE = re.compile(r"^P\d{1,2}$")


def _allowed(value: int | None, allowed) -> int | None:
    """Reject values a truncated last field (e.g. width 16 -> 1) can't fake."""
    return value if value in allowed else None


def _pstate(text: str) -> str | None:
    value = _text(text)
    return value if value is not None and PSTATE_RE.match(value) else None


def _parse_v2(
    columns: list[str],
    readings: list[Reading],
    gpus: list[GpuInfo],
) -> None:
    index = int(columns[_col("index")])
    gpus.append(
        GpuInfo(
            index=index,
            uuid=_text(columns[_col("uuid")]),
            name=_text(columns[_col("name")]) or f"GPU{index}",
            pstate=_pstate(columns[_col("pstate")]),
            power_limit_w=_number(columns[_col("power.limit")]),
            vram_total_mib=_number(columns[_col("memory.total")]),
            sm_clock_max_mhz=_number(columns[_col("clocks.max.sm")]),
            throttle_mask=_throttle_mask(
                columns[_col("clocks_event_reasons.active")]
            ),
            pcie_gen=_allowed(
                _integer(columns[_col("pcie.link.gen.current")]), PCIE_GENS
            ),
            pcie_width=_allowed(
                _integer(columns[_col("pcie.link.width.current")]), PCIE_WIDTHS
            ),
        )
    )
    for column, suffix, kind, unit, label_word in V2_READING_FIELDS:
        value = _number(columns[column])
        if value is None:
            continue
        readings.append(
            Reading(
                key=f"gpu{index}.{suffix}",
                kind=kind,
                label=f"GPU{index} {label_word}",
                unit=unit,
                value=value,
                gpu_index=index,
            )
        )


def parse_nvidia_gpus(
    text: str,
) -> tuple[list[Reading], list[GpuInfo], list[Unreachable]]:
    """Parse the CSV query output into readings, card info and unreachable cards.

    A row counts only when it has exactly ``V2_COLUMNS`` columns. A row
    truncated by the SSH timeout, or shifted by a comma in the GPU name, is
    skipped as a whole so it can never be stored under the wrong kinds.
    """
    readings: list[Reading] = []
    gpus: list[GpuInfo] = []
    unreachable: list[Unreachable] = []

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        match = UNABLE_RE.search(line)
        if match:
            unreachable.append(Unreachable(int(match.group(1)), match.group(2)))
            continue

        columns = [column.strip() for column in line.split(",")]
        if len(columns) != V2_COLUMNS:
            log.debug(
                "skipping nvidia-smi row with %d columns (want %d): %r",
                len(columns),
                V2_COLUMNS,
                line[:120],
            )
            continue

        if _integer(columns[_col("index")]) is None:
            continue
        _parse_v2(columns, readings, gpus)

    return readings, gpus, unreachable
