"""Parse ``ipmitool sensor`` output into fan and temperature readings."""

from __future__ import annotations

import re

from . import Reading

MISSING_VALUES = {"", "na", "n/a", "disabled", "not available"}

CPU_RE = re.compile(r"(?i)cpu")
FAN_NAME_RE = re.compile(r"(?i)(fan|pump)")


def _number(text: str) -> float | None:
    text = text.strip()
    if text.lower() in MISSING_VALUES:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _kind(name: str, unit: str) -> tuple[str, str] | None:
    """Return ``(kind, unit)`` for a kept row, or ``None`` to drop it."""
    if unit == "RPM":
        return "fan_rpm", "RPM"
    if unit == "degrees C":
        return ("cpu_temp" if CPU_RE.search(name) else "board_temp"), "°C"
    # Fans that are not spinning sometimes print an empty unit; keep them as
    # missing rather than silently dropping a sensor that may come back.
    if unit == "" and FAN_NAME_RE.search(name):
        return "fan_rpm", "RPM"
    return None


def parse_ipmi(text: str) -> list[Reading]:
    """Parse sensor rows, keeping only fans and temperatures.

    Volts/Watts/Amps/discrete rows and informational lines (such as
    ``Received a response...``) are ignored.
    """
    readings: list[Reading] = []

    for line in text.splitlines():
        parts = line.split("|")
        if len(parts) < 3:
            continue

        name = parts[0].strip()
        value_text = parts[1].strip()
        unit = parts[2].strip()
        if not name or not value_text:
            continue

        classified = _kind(name, unit)
        if classified is None:
            continue
        kind, unit_label = classified

        readings.append(
            Reading(
                key=f"ipmi.{name}",
                kind=kind,
                label=name,
                unit=unit_label,
                value=_number(value_text),
                gpu_index=None,
            )
        )

    return readings
