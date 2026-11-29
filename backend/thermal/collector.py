"""The polling collector: gather from a host, parse, label and store.

One asyncio task per host, aligned to wall-clock multiples of ``poll_interval_s``
(15 s). The SSH path runs one exec for GPUs, compute apps, processes and the
fans; if that exec fails or times out, the host's BMC is tried for the fan and
temperature data. A failed poll never writes readings, so the last good values
stay on screen, and three consecutive failures surface as ``stale``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from .config import Config, HostCfg
from .parsers import (
    Reading,
    label_gpus,
    parse_compute_apps,
    parse_ipmi,
    parse_nvidia_gpus,
)
from .parsers.nvidia import V2_QUERY_FIELDS
from .sources import BmcSource, SshSource

log = logging.getLogger(__name__)

SSH_TIMEOUT_S = 8.0
IDLE_BELOW = 10.0
PARTIAL_ABOVE = 70.0
FANS_UNAVAILABLE = "fans_unavailable"
STALE_AFTER = 3

SSH_COMMAND = (
    f"nvidia-smi --query-gpu={','.join(V2_QUERY_FIELDS)} "
    "--format=csv,noheader,nounits 2>&1; "
    "echo '@@APPS'; "
    "nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory "
    "--format=csv,noheader,nounits 2>&1; "
    "echo '@@PS'; "
    "ps -eo pid=,ppid=,args= | cut -c1-400; "
    "echo '@@IPMI'; "
    "sudo -n ipmitool sensor 2>&1"
)

_MARKER_RE = re.compile(r"(?m)^@@(?:APPS|PS|IPMI)[ \t]*\r?\n?")


@dataclass(frozen=True)
class PollResult:
    """What one poll did; the API derives freshness from the polls table."""

    host: str
    ts: int
    path: str
    ok: bool
    duration_ms: int
    error: str | None
    readings: int = 0
    fans: int = 0
    gpus: int = 0


# ---------------------------------------------------------------------------
# pure helpers


def split_sections(text: str) -> tuple[str, str, str, str]:
    """Split the one-exec output on its ``@@APPS``/``@@PS``/``@@IPMI`` markers."""
    chunks = _MARKER_RE.split(text or "")
    chunks = (chunks + ["", "", "", ""])[:4]
    return chunks[0], chunks[1], chunks[2], chunks[3]


def bucket_for(util: float | None) -> str | None:
    """idle < 10 %, partial 10..70 %, full > 70 %."""
    if util is None:
        return None
    if util < IDLE_BELOW:
        return "idle"
    if util <= PARTIAL_ABOVE:
        return "partial"
    return "full"


def compute_buckets(readings: list[Reading]) -> dict[str, str]:
    """Bucket every reading: a GPU's own util, or the host's max GPU util."""
    utils = {
        reading.gpu_index: reading.value
        for reading in readings
        if reading.kind == "gpu_util"
        and reading.gpu_index is not None
        and reading.value is not None
    }
    host_max = max(utils.values()) if utils else None

    buckets: dict[str, str] = {}
    for reading in readings:
        util = (
            utils.get(reading.gpu_index, host_max)
            if reading.gpu_index is not None
            else host_max
        )
        bucket = bucket_for(util)
        if bucket is not None:
            buckets[reading.key] = bucket
    return buckets


def host_state(store, host: str) -> str:
    """Freshness for ``/api/hosts``: live | bmc | stale | fans_unavailable."""
    polls = store.polls_recent(host, STALE_AFTER)
    if len(polls) >= STALE_AFTER and not any(poll["ok"] for poll in polls):
        return "stale"
    if polls:
        last = polls[0]
        if last["path"] == "bmc" and last["ok"]:
            return "bmc"
        if (
            last["ok"]
            and last["path"] == "ssh"
            and (last["error"] or "").startswith(FANS_UNAVAILABLE)
        ):
            return "fans_unavailable"
    return "live"


def _error_text(exc: BaseException) -> str:
    message = str(exc).strip()
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return text[:500]


def _fans_detail(ipmi_text: str, fan_rows: int) -> str | None:
    """A poll-level detail when SSH works but the fans could not be read."""
    if "sudo:" in ipmi_text:
        line = next(
            (line.strip() for line in ipmi_text.splitlines() if "sudo:" in line),
            "sudo failed",
        )
        return f"{FANS_UNAVAILABLE}: {line}"
    if fan_rows == 0:
        return f"{FANS_UNAVAILABLE}: 0 fan rows"
    return None


def _duration_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# ---------------------------------------------------------------------------
# polling


async def poll_host(
    host: HostCfg,
    src,
    store,
    cfg: Config,
    now: int,
    *,
    bmc_src=None,
) -> PollResult:
    """Poll one host once and record the result.

    ``src`` is the host's SSH source (injected in tests). ``bmc_src`` is
    optional: by default a ``BmcSource`` is built from ``host.bmc`` only when
    the SSH exec fails and a BMC is configured.
    """
    ts = int(now)
    started = time.monotonic()
    try:
        _code, out, err = await src.run(SSH_COMMAND, timeout=SSH_TIMEOUT_S)
    except Exception as exc:
        return await _poll_bmc_fallback(
            host, store, ts, started, exc, bmc_src
        )
    return _write_ssh_poll(host, store, cfg, ts, started, out, err)


def _write_ssh_poll(
    host: HostCfg,
    store,
    cfg: Config,
    ts: int,
    started: float,
    out: str,
    err: str,
) -> PollResult:
    text = out if not (err or "").strip() else f"{out}\n{err}"
    gpu_text, apps_text, ps_text, ipmi_text = split_sections(text)

    readings, gpus, unreachable = parse_nvidia_gpus(gpu_text)
    ipmi_readings = parse_ipmi(ipmi_text)
    everything = [*readings, *ipmi_readings]
    fan_rows = sum(1 for reading in ipmi_readings if reading.kind == "fan_rpm")

    apps = parse_compute_apps(apps_text)
    labels = label_gpus(gpus, apps, ps_text, cfg.workload_labels)

    store.write_readings(host.name, ts, everything, compute_buckets(everything))
    store.set_gpu_info(host.name, ts, gpus)
    store.set_workloads(
        host.name, ts, labels, [item.index for item in unreachable]
    )
    store.set_unreachable(host.name, ts, unreachable)

    error = _fans_detail(ipmi_text, fan_rows)
    duration = _duration_ms(started)
    store.record_poll(host.name, ts, "ssh", True, duration, error)
    return PollResult(
        host=host.name,
        ts=ts,
        path="ssh",
        ok=True,
        duration_ms=duration,
        error=error,
        readings=len(everything),
        fans=fan_rows,
        gpus=len(gpus),
    )


async def _poll_bmc_fallback(
    host: HostCfg,
    store,
    ts: int,
    started: float,
    ssh_exc: BaseException,
    bmc_src,
) -> PollResult:
    bmc = bmc_src
    if bmc is None and host.bmc is not None:
        bmc = BmcSource(host.bmc)

    if bmc is None:
        error = f"ssh: {_error_text(ssh_exc)}"
        duration = _duration_ms(started)
        store.record_poll(host.name, ts, "none", False, duration, error)
        return PollResult(
            host=host.name,
            ts=ts,
            path="none",
            ok=False,
            duration_ms=duration,
            error=error,
        )

    try:
        code, out, err = await bmc.run(timeout=SSH_TIMEOUT_S)
        if int(code) != 0:
            detail = (err or out or "").strip()
            raise RuntimeError(
                f"ipmitool exited {code}" + (f": {detail[:200]}" if detail else "")
            )
    except Exception as bmc_exc:
        error = f"ssh: {_error_text(ssh_exc)}; bmc: {_error_text(bmc_exc)}"
        duration = _duration_ms(started)
        store.record_poll(host.name, ts, "none", False, duration, error)
        return PollResult(
            host=host.name,
            ts=ts,
            path="none",
            ok=False,
            duration_ms=duration,
            error=error,
        )

    text = out if not (err or "").strip() else f"{out}\n{err}"
    readings = parse_ipmi(text)
    fan_rows = sum(1 for reading in readings if reading.kind == "fan_rpm")
    # No GPU data on this path; the bucket is unknown, not idle.
    store.write_readings(host.name, ts, readings, None)

    duration = _duration_ms(started)
    store.record_poll(host.name, ts, "bmc", True, duration, None)
    return PollResult(
        host=host.name,
        ts=ts,
        path="bmc",
        ok=True,
        duration_ms=duration,
        error=None,
        readings=len(readings),
        fans=fan_rows,
    )


# ---------------------------------------------------------------------------
# the loop


async def _invoke_on_poll(
    on_poll: Callable[[str, int], Awaitable] | None, host_name: str, ts: int
) -> None:
    if on_poll is None:
        return
    try:
        await on_poll(host_name, ts)
    except Exception:  # noqa: BLE001 - a hook must never kill the collector
        log.exception("on_poll failed for %s", host_name)


async def _host_loop(
    host: HostCfg,
    store,
    cfg: Config,
    on_poll,
    source_factory,
    clock,
    sleep,
) -> None:
    interval = max(1, int(cfg.poll_interval_s or 15))
    src = source_factory(host)
    try:
        while True:
            now = clock()
            target = (math.floor(now / interval) + 1) * interval
            await sleep(max(0.0, target - now))
            ts = int(target)
            try:
                await poll_host(host, src, store, cfg, ts)
            except Exception:  # noqa: BLE001 - one bad poll is not fatal
                log.exception("poll crashed for %s", host.name)
            await _invoke_on_poll(on_poll, host.name, ts)
    finally:
        close = getattr(src, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001 - shutdown best effort
                pass


async def run_collector(
    cfg: Config,
    store,
    on_poll: Callable[[str, int], Awaitable] | None = None,
    *,
    source_factory=SshSource,
    clock=time.time,
    sleep=asyncio.sleep,
) -> None:
    """Run one task per host forever, aligned to poll intervals.

    ``on_poll(host_name, ts)`` runs after every poll (Task 6 hooks the rules
    and notifications onto it); its exceptions are logged and swallowed.
    """
    tasks = [
        asyncio.create_task(
            _host_loop(host, store, cfg, on_poll, source_factory, clock, sleep),
            name=f"collector-{host.name}",
        )
        for host in cfg.hosts
    ]
    if not tasks:
        await asyncio.Event().wait()
        return
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
