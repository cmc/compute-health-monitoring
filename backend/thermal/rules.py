"""The rules engine: turn stored readings into events, and ntfy onto events.

``evaluate(store, cfg, host, now)`` is called after every poll.  It compares
the host's newest samples with the 14-day baselines and returns the events it
opened or closed as :class:`EventChange` objects.  ``RulesHooks`` enqueues
those and a single sender task delivers them to ntfy off the poll loop.

Rule names, severities and messages follow spec §6.3 and the §14 amendment
(``gpu_unreachable``, fan presence, ``steady_fans``).  The sustained part of
a rule lives in its window: a deviation rule compares the 10-minute average,
``fan_dead`` needs two consecutive polls, ``fan_stuck`` needs a 10-minute
spread and ``host_stale`` needs three failed polls.  ``gpu_unreachable`` and
the absolute temperature rules open immediately (spec: "no sustain").  A
deviation window only counts when at least 80 % of its samples belong to the
sensor's current bucket, so a workload transition cannot compare full-load
data with an idle baseline.

Every open event closes after its condition has been clear for five minutes;
a rule whose input disappears (learning bucket, incomplete window, a sensor
that stops reporting) is treated as clear so the event can never get stuck.
The clear timers are kept in memory (the events table has no field for them).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from functools import lru_cache

from .baseline import MIN_SAMPLES, recompute_baselines as _recompute_baselines
from .config import Config
from .notify import Ntfy
from .store import Store

log = logging.getLogger(__name__)

WINDOW_S = 600
CLEAR_AFTER_S = 300
BUCKET_SHARE = 0.8
FANS_UNAVAILABLE = "fans_unavailable"

DEFAULT_STEADY_FANS = (r"(?i)pump", r"(?i)usb4", r"(?i)m\.2")

DEFAULT_THRESHOLDS = {
    "fan_dead_polls": 2,
    "fan_stuck_pct": 5.0,
    "fan_stuck_gpu_c": 80.0,
    "fan_low_ratio": 0.75,
    "fan_high_ratio": 1.25,
    "gpu_hot_delta_c": 5.0,
    "memjct_hot_delta_c": 6.0,
    "gpu_abs_warn_c": 83.0,
    "gpu_abs_hot_c": 90.0,
    "memjct_abs_warn_c": 95.0,
    "memjct_abs_hot_c": 105.0,
    "stale_polls": 3,
    "window_s": WINDOW_S,
    "clear_after_s": CLEAR_AFTER_S,
}

BUCKET_PHRASES = {"idle": "idle", "partial": "partial load", "full": "full load"}
BUCKET_ADJECTIVES = {"idle": "idle", "partial": "partial-load", "full": "full-load"}

# rule -> 5-minute-clear start timestamp, keyed by (host, rule, sensor_id).
_CLEAR_SINCE: dict[tuple[str, str, int | None], int] = {}
_UNKNOWN_THRESHOLDS: set[str] = set()


@dataclass(frozen=True)
class EventChange:
    """One event lifecycle step; ``kind`` is ``"open"`` or ``"close"``."""

    kind: str
    event: dict


def reset_state() -> None:
    """Forget every in-memory clear timer (tests and a process restart)."""
    _CLEAR_SINCE.clear()
    _UNKNOWN_THRESHOLDS.clear()


def thresholds(cfg: Config) -> dict:
    """§6.3 defaults with the config's overrides applied on top."""
    configured = dict(cfg.thresholds or {})
    unknown = set(configured) - set(DEFAULT_THRESHOLDS)
    for key in sorted(unknown - _UNKNOWN_THRESHOLDS):
        log.warning("unknown thresholds key %r is ignored", key)
    _UNKNOWN_THRESHOLDS.update(unknown)

    values = dict(DEFAULT_THRESHOLDS)
    values.update(configured)
    return values


def _pretty(host: str) -> str:
    """Display form of a host id: `gpu-02` -> `GPU 02`."""
    if not host:
        return host
    head, _, rest = host.partition("-")
    if rest and head.isalpha():
        return f"{head.upper()} {rest.replace('-', ' ')}"
    return host[:1].upper() + host[1:]


@lru_cache(maxsize=16)
def _compile(patterns: tuple[str, ...]) -> tuple[re.Pattern, ...]:
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error:
            log.warning("invalid steady_fans pattern: %r", pattern)
    return tuple(compiled)


def _steady_patterns(cfg: Config) -> tuple[re.Pattern, ...]:
    # Config entries extend the §14 defaults; they never remove an exemption.
    patterns = DEFAULT_STEADY_FANS + tuple(p for p in (cfg.steady_fans or []) if p)
    return _compile(patterns)


def _is_steady(cfg: Config, row: dict) -> bool:
    for pattern in _steady_patterns(cfg):
        if pattern.search(str(row.get("label") or "")) or pattern.search(
            str(row.get("key") or "")
        ):
            return True
    return False


@dataclass
class _Context:
    cfg: Config
    host: str
    now: int
    interval: int
    thresholds: dict
    rows: list[dict]
    samples: dict[int, dict[int, tuple[float, str | None]]]
    baselines: dict[int, dict[str, dict]]
    open_events: dict[tuple[str, int | None], dict]
    polls: list[dict]
    unreachable: list[dict]
    workloads: dict[int, str]

    @property
    def live(self) -> bool:
        """True when the newest poll succeeded (or none has been recorded)."""
        return not self.polls or bool(self.polls[0]["ok"])

    @property
    def poll_ts(self) -> list[int]:
        """The newest poll timestamps, or the sample timestamps in a test."""
        if self.polls:
            return [int(poll["ts"]) for poll in self.polls]
        stamps = {ts for series in self.samples.values() for ts in series}
        return sorted(stamps, reverse=True)

    def fresh(self, row: dict, seconds: int | None = None) -> bool:
        limit = 2 * self.interval if seconds is None else seconds
        return row.get("ts") is not None and int(row["ts"]) >= self.now - limit

    def sample_at(self, sensor_id: int, ts: int) -> float | None:
        sample = self.samples.get(int(sensor_id), {}).get(int(ts))
        return None if sample is None else sample[0]

    def fan_reported(self, ts: int) -> bool:
        """True when any fan on the host has a sample at this poll."""
        return any(
            row["kind"] == "fan_rpm" and self.sample_at(int(row["id"]), ts) is not None
            for row in self.rows
        )

    def poll_error(self, ts: int) -> str:
        return next(
            (str(poll.get("error") or "") for poll in self.polls if poll["ts"] == ts),
            "",
        )


def _load(store: Store, cfg: Config, host: str, now: int) -> _Context:
    conf = thresholds(cfg)
    interval = max(1, int(cfg.poll_interval_s or 15))
    window_s = int(conf["window_s"] or WINDOW_S)

    rows = [row for row in store.latest() if row["host"] == host]
    sensor_ids = {int(row["id"]) for row in rows}

    samples: dict[int, dict[int, tuple[float, str | None]]] = {
        sensor_id: {} for sensor_id in sensor_ids
    }
    if sensor_ids:
        conn = store.reader()
        try:
            sample_rows = conn.execute(
                """
                SELECT r.sensor_id, r.ts, r.value, r.bucket
                FROM readings r
                JOIN sensors s ON s.id = r.sensor_id
                WHERE s.host = ? AND r.ts >= ? AND r.ts <= ?
                ORDER BY r.sensor_id, r.ts
                """,
                (host, now - window_s - interval * 2, now),
            ).fetchall()
        finally:
            conn.close()
        for row in sample_rows:
            samples.setdefault(int(row["sensor_id"]), {})[int(row["ts"])] = (
                float(row["value"]),
                row["bucket"],
            )

    baselines: dict[int, dict[str, dict]] = {}
    workloads: dict[int, str] = {}
    conn = store.reader()
    try:
        for row in conn.execute(
            "SELECT sensor_id, bucket, n, p05, p50, p95 FROM baselines"
        ):
            sensor_id = int(row["sensor_id"])
            if sensor_id in sensor_ids:
                baselines.setdefault(sensor_id, {})[row["bucket"]] = {
                    "n": int(row["n"]),
                    "p05": float(row["p05"]),
                    "p50": float(row["p50"]),
                    "p95": float(row["p95"]),
                }
        for row in conn.execute(
            "SELECT gpu_index, label FROM workload "
            "WHERE host = ? AND end_ts IS NULL ORDER BY start_ts, id",
            (host,),
        ):
            workloads[int(row["gpu_index"])] = row["label"]
    finally:
        conn.close()

    open_events = {
        (event["rule"], event["sensor_id"]): event
        for event in store.open_events()
        if event["host"] == host
    }
    polls = store.polls_recent(host, max(3, int(conf["stale_polls"] or 3)))
    unreachable = [item for item in store.unreachable() if item["host"] == host]

    # Drop clear timers for events that are no longer open (closed elsewhere).
    for key in list(_CLEAR_SINCE):
        if key[0] == host and (key[1], key[2]) not in open_events:
            _CLEAR_SINCE.pop(key, None)

    return _Context(
        cfg=cfg,
        host=host,
        now=now,
        interval=interval,
        thresholds=conf,
        rows=rows,
        samples=samples,
        baselines=baselines,
        open_events=open_events,
        polls=polls,
        unreachable=unreachable,
        workloads=workloads,
    )


# ---------------------------------------------------------------------------
# window helpers


@dataclass(frozen=True)
class _Window:
    average: float
    latest: float
    complete: bool
    share: float


def _window(
    ctx: _Context, sensor_id: int, bucket: str | None = None
) -> _Window | None:
    """The 10-minute window average for one sensor (and one bucket).

    With a bucket, only samples tagged with it are averaged, and ``share`` is
    their fraction of the whole window.  A workload transition therefore does
    not compare the outgoing bucket's samples with the new bucket's baseline:
    the caller requires ``share >= BUCKET_SHARE``.  ``complete`` is about the
    whole window, independent of the bucket.
    """
    span = int(ctx.thresholds["window_s"] or WINDOW_S)
    pairs = [
        (ts, value, sample_bucket)
        for ts, (value, sample_bucket) in ctx.samples.get(int(sensor_id), {}).items()
        if ts >= ctx.now - span
    ]
    if not pairs:
        return None
    pairs.sort()
    latest = pairs[-1][1]
    selected = (
        pairs if bucket is None else [pair for pair in pairs if pair[2] == bucket]
    )
    if not selected:
        return None
    average = sum(value for _, value, _ in selected) / len(selected)
    oldest = pairs[0][0]
    # A gap at the front means the average is not yet a 10-minute average.
    complete = oldest <= ctx.now - span + 2 * ctx.interval
    return _Window(
        average=average,
        latest=latest,
        complete=complete,
        share=len(selected) / len(pairs),
    )


def _baseline(ctx: _Context, row: dict) -> dict | None:
    bucket = row.get("bucket")
    if not bucket:
        return None
    baseline = ctx.baselines.get(int(row["id"]), {}).get(bucket)
    if baseline is None or int(baseline.get("n", 0)) < MIN_SAMPLES:
        return None
    return baseline


def _temperature_name(ctx: _Context, row: dict) -> str:
    gpu_index = row.get("gpu_index")
    name = f"GPU{gpu_index}" if gpu_index is not None else row["label"]
    workload = ctx.workloads.get(int(gpu_index)) if gpu_index is not None else None
    return f"{name} ({workload})" if workload else name


def _temp(value: float) -> str:
    return f"{value:.0f}"


def _rpm(value: float) -> str:
    return f"{value:,.0f}"


def _fan_hint(ctx: _Context, row: dict) -> str:
    """The "nearby fan" hint from §6.3: a fan on this host with a fan_* event."""
    for event in ctx.open_events.values():
        if not str(event["rule"]).startswith("fan_"):
            continue
        fan_id = event["sensor_id"]
        if fan_id is None:
            continue
        fan = next((item for item in ctx.rows if int(item["id"]) == fan_id), None)
        if fan is None:
            continue
        current = fan.get("value")
        status = (
            f"at {_rpm(current)} RPM" if current is not None else "not reporting"
        )
        text = f" Nearby fan {fan['label']} is {status}"
        baseline = ctx.baselines.get(fan_id, {}).get(fan.get("bucket"))
        if baseline is not None:
            text += f", usually {_rpm(baseline['p50'])} RPM at this load"
        return text + ". A failed or stuck fan is the likely cause."
    return ""


# ---------------------------------------------------------------------------
# state machine


def _reconcile(
    store: Store,
    ctx: _Context,
    changes: list[EventChange],
    *,
    rule: str,
    sensor_id: int | None,
    severity: str,
    holds: bool,
    clear: bool,
    message: str,
    value: float | None,
    escalate: bool = False,
) -> None:
    """Open, update or (after five clear minutes) close one rule instance.

    ``escalate`` closes an open lower-severity rule at once (no clear timer)
    because a higher-severity rule on the same sensor now holds.
    """
    key = (ctx.host, rule, sensor_id)
    existing = ctx.open_events.get((rule, sensor_id))
    close_after = int(ctx.thresholds["clear_after_s"] or CLEAR_AFTER_S)

    if existing is not None and escalate:
        store.close_event(int(existing["id"]), ctx.now)
        closed = dict(existing)
        closed["end_ts"] = ctx.now
        changes.append(EventChange("close", closed))
        ctx.open_events.pop((rule, sensor_id), None)
        _CLEAR_SINCE.pop(key, None)
        log.info("event %s escalated/closed: %s", closed["id"], rule)
        return

    if existing is not None:
        if clear:
            since = _CLEAR_SINCE.get(key)
            if since is None:
                _CLEAR_SINCE[key] = ctx.now
            elif ctx.now - since >= close_after:
                store.close_event(int(existing["id"]), ctx.now)
                closed = dict(existing)
                closed["end_ts"] = ctx.now
                changes.append(EventChange("close", closed))
                ctx.open_events.pop((rule, sensor_id), None)
                _CLEAR_SINCE.pop(key, None)
                log.info("event %s closed: %s", closed["id"], rule)
        else:
            _CLEAR_SINCE.pop(key, None)

        if holds and value is not None:
            store.update_event(int(existing["id"]), float(value), ctx.now)
        return

    _CLEAR_SINCE.pop(key, None)
    if not holds:
        return

    event_id = store.open_event(
        ctx.host, sensor_id, rule, severity, message, ctx.now, value
    )
    event = {
        "id": event_id,
        "host": ctx.host,
        "sensor_id": sensor_id,
        "rule": rule,
        "severity": severity,
        "message": message,
        "start_ts": ctx.now,
        "end_ts": None,
        "last_value": value,
        "acked_at": None,
    }
    ctx.open_events[(rule, sensor_id)] = event
    changes.append(EventChange("open", event))
    log.info("event %s opened: %s (%s)", event_id, rule, severity)


# ---------------------------------------------------------------------------
# rules


def _dead_sample(ctx: _Context, sensor_id: int, ts: int) -> bool:
    """A fan sample that reads as dead at one poll.

    A zero is a dead fan.  A missing sample is only evidence of a dead fan
    when the host's other fans still answered in that poll; a host-wide IPMI
    outage (or the collector's ``fans_unavailable`` marker) is not a dead fan.
    """
    value = ctx.sample_at(sensor_id, ts)
    if value is not None:
        return value <= 0
    if ctx.poll_error(ts).startswith(FANS_UNAVAILABLE):
        return False
    return ctx.fan_reported(ts)


def _fan_rules(store: Store, ctx: _Context, changes: list[EventChange]) -> None:
    conf = ctx.thresholds
    gpu_hot = any(
        row["kind"] == "gpu_core"
        and ctx.fresh(row)
        and row.get("value") is not None
        and float(row["value"]) > float(conf["fan_stuck_gpu_c"])
        for row in ctx.rows
    )

    for row in ctx.rows:
        if row["kind"] != "fan_rpm":
            continue
        sensor_id = int(row["id"])
        latest = None if row.get("value") is None else float(row["value"])
        fresh = ctx.fresh(row)

        if row.get("present"):
            needed = int(conf["fan_dead_polls"] or 2)
            recent = ctx.polls[:needed]
            polls_ok = not recent or all(poll["ok"] for poll in recent)
            poll_ts = ctx.poll_ts[:needed]
            dead = (
                polls_ok
                and len(poll_ts) >= needed
                and all(_dead_sample(ctx, sensor_id, ts) for ts in poll_ts)
            )
            newest = poll_ts[0] if poll_ts else None
            value_now = (
                None if newest is None else ctx.sample_at(sensor_id, newest)
            )
            # Clear when the newest poll shows the fan spinning again, or when
            # the newest poll cannot say anything at all (IPMI down / no fan
            # rows): an unevaluable rule must start its clear timer instead of
            # holding the event open forever.
            recovered = value_now is not None and value_now > 0
            unevaluable = value_now is None and (
                newest is None or not _dead_sample(ctx, sensor_id, newest)
            )
            _reconcile(
                store,
                ctx,
                changes,
                rule="fan_dead",
                sensor_id=sensor_id,
                severity="critical",
                holds=dead,
                clear=recovered or unevaluable,
                message=(
                    f"Fan {row['label']} reads 0 RPM or no longer reports while "
                    "the host is live. Check the fan and its cable."
                ),
                value=ctx.sample_at(sensor_id, poll_ts[0]) if poll_ts else None,
            )

            if not _is_steady(ctx.cfg, row):
                window = _window(ctx, sensor_id)
                stuck = False
                if (
                    window is not None
                    and window.complete
                    and fresh
                    and latest is not None
                    and latest > 0
                ):
                    values = [
                        value
                        for ts, (value, _bucket) in ctx.samples.get(
                            sensor_id, {}
                        ).items()
                        if ts >= ctx.now - int(conf["window_s"] or WINDOW_S)
                    ]
                    mean = sum(values) / len(values)
                    spread = (max(values) - min(values)) / mean if mean else 1.0
                    stuck = spread * 100.0 < float(conf["fan_stuck_pct"]) and gpu_hot
                _reconcile(
                    store,
                    ctx,
                    changes,
                    rule="fan_stuck",
                    sensor_id=sensor_id,
                    severity="warning",
                    holds=stuck,
                    clear=not stuck,
                    message=(
                        f"Fan {row['label']} is stuck at "
                        f"{_rpm(window.latest if window else latest or 0)} RPM "
                        "while a GPU is above "
                        f"{_temp(float(conf['fan_stuck_gpu_c']))} °C. "
                        "Check the fan."
                    ),
                    value=latest,
                )

        baseline = _baseline(ctx, row)
        bucket = row.get("bucket")
        window = _window(ctx, sensor_id, bucket) if baseline is not None else None
        p50 = float(baseline["p50"]) if baseline is not None else 0.0
        low_ratio = float(conf["fan_low_ratio"])
        high_ratio = float(conf["fan_high_ratio"])
        phrase = BUCKET_PHRASES.get(str(bucket), str(bucket))
        reading = window.average if window is not None else (latest or 0.0)

        # A stopped fan is fan_dead's story, not a deviation story.  When the
        # baseline is missing (learning), the window is incomplete, or the
        # sensor stopped reporting, the rule cannot evaluate: holds=False and
        # its clear timer runs, so an open event can never become stuck.
        stopped = latest is not None and latest <= 0
        evaluable = (
            baseline is not None
            and fresh
            and latest is not None
            and not stopped
            and window is not None
            and window.complete
            and window.share >= BUCKET_SHARE
        )

        low = evaluable and window.average < p50 * low_ratio
        _reconcile(
            store,
            ctx,
            changes,
            rule="fan_low_vs_normal",
            sensor_id=sensor_id,
            severity="warning",
            holds=low,
            clear=(not evaluable)
            or (latest is not None and latest >= p50 * low_ratio),
            message=(
                f"Fan {row['label']} is at {_rpm(reading)} RPM, "
                f"usually {_rpm(p50)} RPM at {phrase}. "
                "A failed or stuck fan is the likely cause."
            ),
            value=latest,
        )
        high = evaluable and window.average > p50 * high_ratio
        _reconcile(
            store,
            ctx,
            changes,
            rule="fan_high_vs_normal",
            sensor_id=sensor_id,
            severity="info",
            holds=high,
            clear=(not evaluable)
            or (latest is not None and latest <= p50 * high_ratio),
            message=(
                f"Fan {row['label']} is at {_rpm(reading)} RPM, "
                f"usually {_rpm(p50)} RPM at {phrase}. "
                "Something else may be heating the host."
            ),
            value=latest,
        )


def _gpu_rules(store: Store, ctx: _Context, changes: list[EventChange]) -> None:
    conf = ctx.thresholds
    for row in ctx.rows:
        kind = row["kind"]
        if kind not in ("gpu_core", "gpu_memjct"):
            continue
        sensor_id = int(row["id"])
        latest = None if row.get("value") is None else float(row["value"])
        fresh = ctx.fresh(row)
        label = _temperature_name(ctx, row)

        if kind == "gpu_core":
            warn_at = float(conf["gpu_abs_warn_c"])
            hot_at = float(conf["gpu_abs_hot_c"])
            warn_rule, hot_rule = "gpu_abs_warn", "gpu_abs_hot"
            subject = label
            delta = float(conf["gpu_hot_delta_c"])
            deviation_rule = "gpu_hot_vs_normal"
        else:
            warn_at = float(conf["memjct_abs_warn_c"])
            hot_at = float(conf["memjct_abs_hot_c"])
            warn_rule, hot_rule = "memjct_abs_warn", "memjct_abs_hot"
            subject = f"{label} memory junction"
            delta = float(conf["memjct_hot_delta_c"])
            deviation_rule = "memjct_hot_vs_normal"

        hot_now = fresh and latest is not None and latest >= hot_at
        warn_now = fresh and latest is not None and latest >= warn_at
        hot_open = (hot_rule, sensor_id) in ctx.open_events

        # One escalating condition per sensor: while the critical rule holds,
        # the warning must not be open (close it now, and do not open it).
        _reconcile(
            store,
            ctx,
            changes,
            rule=warn_rule,
            sensor_id=sensor_id,
            severity="warning",
            holds=warn_now and not hot_now and not hot_open,
            clear=hot_open
            or not fresh
            or latest is None
            or latest < warn_at,
            message=(
                f"{subject} is at {_temp(latest if latest is not None else 0)} "
                f"°C (warning threshold {_temp(warn_at)} °C)."
            ),
            value=latest,
            escalate=hot_now,
        )
        _reconcile(
            store,
            ctx,
            changes,
            rule=hot_rule,
            sensor_id=sensor_id,
            severity="critical",
            holds=hot_now,
            clear=not fresh or latest is None or latest < hot_at,
            message=(
                f"{subject} is at {_temp(latest if latest is not None else 0)} "
                f"°C (critical threshold {_temp(hot_at)} °C)."
            ),
            value=latest,
        )

        baseline = _baseline(ctx, row)
        bucket = str(row.get("bucket"))
        window = _window(ctx, sensor_id, bucket) if baseline is not None else None
        phrase = BUCKET_PHRASES.get(bucket, bucket)
        adjective = BUCKET_ADJECTIVES.get(bucket, bucket)
        normal = float(baseline["p50"]) if baseline is not None else 0.0
        limit = float(baseline["p95"]) + delta if baseline is not None else 0.0
        reading = window.average if window is not None else (latest or 0.0)

        # The window is only usable while it is complete and its samples
        # mostly belong to the sensor's current bucket (see _window).
        evaluable = (
            baseline is not None
            and fresh
            and latest is not None
            and row.get("bucket") is not None
            and window is not None
            and window.complete
            and window.share >= BUCKET_SHARE
        )
        message = (
            f"{subject} is running {_temp(reading)} °C at {phrase}. Its usual "
            f"{adjective} "
            f"{'memory-junction temperature' if kind == 'gpu_memjct' else 'temperature'} "
            f"is {_temp(normal)} °C (14-day median)."
        )
        if kind == "gpu_core":
            message += _fan_hint(ctx, row)
        _reconcile(
            store,
            ctx,
            changes,
            rule=deviation_rule,
            sensor_id=sensor_id,
            severity="warning",
            holds=evaluable and window.average > limit,
            clear=(not evaluable) or (latest is not None and latest <= limit),
            message=message,
            value=latest,
        )


def _host_rules(store: Store, ctx: _Context, changes: list[EventChange]) -> None:
    conf = ctx.thresholds
    stale_polls = int(conf["stale_polls"] or 3)
    failures = ctx.polls[:stale_polls]
    stale = len(failures) >= stale_polls and all(not poll["ok"] for poll in failures)
    last_error = next(
        (poll["error"] for poll in failures if poll.get("error")), None
    )

    message = (
        f"Host {_pretty(ctx.host)} has not answered for {len(failures)} polls. "
        "Last values are kept on screen."
    )
    if last_error:
        message += f" Last error: {last_error}"
    _reconcile(
        store,
        ctx,
        changes,
        rule="host_stale",
        sensor_id=None,
        severity="warning",
        holds=stale,
        clear=bool(ctx.polls) and bool(ctx.polls[0]["ok"]),
        message=message,
        value=None,
    )

    items = sorted(ctx.unreachable, key=lambda item: int(item["gpu_index"]))
    if len(items) == 1:
        item = items[0]
        message = (
            f"{_pretty(ctx.host)} GPU{item['gpu_index']} ({item['bus_id']}) is "
            "not reachable by the NVIDIA driver."
        )
    elif items:
        listing = ", ".join(
            f"GPU{item['gpu_index']} ({item['bus_id']})" for item in items
        )
        message = (
            f"{_pretty(ctx.host)} GPUs {listing} are not reachable by the "
            "NVIDIA driver."
        )
    else:
        message = f"{_pretty(ctx.host)} has no unreachable GPUs."
    _reconcile(
        store,
        ctx,
        changes,
        rule="gpu_unreachable",
        sensor_id=None,
        severity="warning",
        holds=bool(items),
        clear=not items,
        message=message,
        value=None,
    )


# ---------------------------------------------------------------------------
# the seam


def evaluate(store: Store, cfg: Config, host: str, now: int) -> list[EventChange]:
    """Evaluate every rule for one host after one poll."""
    ctx = _load(store, cfg, str(host), int(now))
    changes: list[EventChange] = []

    if ctx.live:
        _fan_rules(store, ctx, changes)
        _gpu_rules(store, ctx, changes)
    _host_rules(store, ctx, changes)
    return changes


class RulesHooks:
    """``create_app``'s hook object: rules, baselines and ntfy.

    ``evaluate`` runs inline (in a worker thread), but delivery is decoupled:
    changes go on one queue and a single sender task owns every ntfy request.
    A slow or hung push server therefore never delays a poll (spec §6.4).  The
    sender task starts lazily on the running loop and ``aclose`` cancels it and
    closes the HTTP client when the app shuts down.
    """

    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store
        self.ntfy = Ntfy(cfg.notify)
        self._queue: asyncio.Queue | None = None
        self._sender: asyncio.Task | None = None

    def _ensure_sender(self) -> asyncio.Queue:
        if self._sender is None or self._sender.done():
            self._queue = asyncio.Queue()
            self._sender = asyncio.get_running_loop().create_task(
                self._send_loop(self._queue), name="ntfy-sender"
            )
        # _queue is set whenever _sender is live.
        return self._queue

    async def _send_loop(self, queue: asyncio.Queue) -> None:
        while True:
            change = await queue.get()
            try:
                await self.ntfy.send(change)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a push must never stop delivery
                log.exception("ntfy send failed for event %s", change.event.get("id"))
            finally:
                queue.task_done()

    async def after_poll(self, host: str, ts: int) -> None:
        # The SQLite work is synchronous; keep it off the collector's loop.
        changes = await asyncio.to_thread(evaluate, self.store, self.cfg, host, int(ts))
        if not changes:
            return
        queue = self._ensure_sender()
        for change in changes:
            queue.put_nowait(change)

    async def aclose(self) -> None:
        """Stop the sender and close the HTTP client (app shutdown)."""
        sender, self._sender = self._sender, None
        self._queue = None
        if sender is not None and not sender.done():
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        await self.ntfy.close()

    def recompute_baselines(self, now: int) -> None:
        _recompute_baselines(self.store, int(now))
