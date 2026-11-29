"""The dashboard's HTTP API, implementing the contract exactly.

Every handler is synchronous: the store's read methods open their own
read-only SQLite connections, and the queries are small. The app state
(``request.app.state``) carries the config, the store, the lifecycle flags and
the Task 5 hook object.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from .collector import host_state
from .parsers.nvidia import decode_throttle

FANS_ERROR = "ipmitool needs passwordless sudo"
POLL_FRESH_S = 60

# Most severe first; used to pick a sensor's badge event.
_SEVERITY_RANK = {"info": 1, "warning": 2, "critical": 3}

router = APIRouter()


def _store(request: Request):
    return request.app.state.store


def _cfg(request: Request):
    return request.app.state.cfg


def _window(frm: int | None, to: int | None) -> tuple[int, int]:
    """Default to the last hour; timestamps are integer unix seconds."""
    end = int(time.time()) if to is None else int(to)
    start = end - 3600 if frm is None else int(frm)
    return start, end


def _parse_ids(ids: str) -> list[int]:
    parsed: list[int] = []
    for part in (ids or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            parsed.append(int(part))
        except ValueError:
            continue
    return list(dict.fromkeys(parsed))


def _baseline_map(store) -> dict[tuple[int, str], dict]:
    """All baselines in one read connection (avoids one per sensor)."""
    conn = store.reader()
    try:
        rows = conn.execute(
            "SELECT sensor_id, bucket, p05, p50, p95 FROM baselines"
        ).fetchall()
    finally:
        conn.close()
    return {
        (int(row["sensor_id"]), row["bucket"]): {
            "p05": float(row["p05"]),
            "p50": float(row["p50"]),
            "p95": float(row["p95"]),
        }
        for row in rows
    }


def _workload_map(store) -> dict[tuple[str, int], str]:
    """Open workload label per (host, gpu_index).

    Reads ``end_ts IS NULL`` directly: the collector's interval start is
    aligned to the next 15 s tick, so a wall-clock window would miss an
    interval written a few seconds ahead. ``reader()`` exists for exactly
    this kind of ad-hoc API query.
    """
    conn = store.reader()
    try:
        rows = conn.execute(
            "SELECT host, gpu_index, label FROM workload "
            "WHERE end_ts IS NULL ORDER BY start_ts, id"
        ).fetchall()
    finally:
        conn.close()
    return {
        (row["host"], int(row["gpu_index"])): row["label"] for row in rows
    }


def _event_map(store) -> dict[int, dict]:
    """The most severe open event per sensor (newest breaks a severity tie)."""
    result: dict[int, dict] = {}
    for event in store.open_events():
        sensor_id = event["sensor_id"]
        if sensor_id is None:
            continue
        key = int(sensor_id)
        current = result.get(key)
        rank = (_SEVERITY_RANK.get(event["severity"], 0), event["start_ts"], event["id"])
        if current is None:
            result[key] = event
            continue
        current_rank = (
            _SEVERITY_RANK.get(current["severity"], 0),
            current["start_ts"],
            current["id"],
        )
        if rank > current_rank:
            result[key] = event
    return result


def _event_badge(event: dict | None) -> dict | None:
    if event is None:
        return None
    return {
        "id": event["id"],
        "rule": event["rule"],
        "severity": event["severity"],
    }


# ---------------------------------------------------------------------------
# hosts and sensors


@router.get("/api/hosts")
def get_hosts(request: Request) -> list[dict]:
    """Every configured host, even before its first poll."""
    store, cfg = _store(request), _cfg(request)
    hosts: list[dict] = []
    for host in cfg.hosts:
        polls = store.polls_recent(host.name, 3)
        last = polls[0] if polls else None
        state = host_state(store, host.name) if polls else "stale"

        if state == "fans_unavailable":
            last_error: str | None = FANS_ERROR
        elif last is not None and not last["ok"]:
            last_error = last["error"]
        else:
            last_error = None

        hosts.append(
            {
                "name": host.name,
                "state": state,
                "last_poll_ts": None if last is None else int(last["ts"]),
                "last_path": "none" if last is None else last["path"],
                "last_error": last_error,
            }
        )
    return hosts


@router.get("/api/sensors")
def get_sensors(request: Request) -> list[dict]:
    """Latest value per sensor, decorated for the tiles."""
    store = _store(request)
    rows = store.latest()
    baselines = _baseline_map(store)
    workloads = _workload_map(store)
    events = _event_map(store)

    sensors: list[dict] = []
    for row in rows:
        bucket = row["bucket"]
        baseline = baselines.get((int(row["id"]), bucket)) if bucket else None
        gpu_index = row["gpu_index"]
        workload = None
        if row["key"].startswith("gpu") and gpu_index is not None:
            workload = workloads.get((row["host"], int(gpu_index)))

        sensors.append(
            {
                "id": int(row["id"]),
                "host": row["host"],
                "key": row["key"],
                "kind": row["kind"],
                "label": row["label"],
                "unit": row["unit"],
                "gpu_index": None if gpu_index is None else int(gpu_index),
                "value": row["value"],
                "ts": row["ts"],
                "bucket": bucket,
                "baseline": baseline,
                "learning": baseline is None,
                "present": row["present"],
                "workload": workload,
                "open_event": _event_badge(events.get(int(row["id"]))),
            }
        )
    return sensors


# ---------------------------------------------------------------------------
# history


@router.get("/api/series")
def get_series(
    request: Request,
    ids: str = "",
    frm: int | None = Query(default=None, alias="from"),
    to: int | None = Query(default=None),
    points: int = 2000,
) -> dict:
    frm, to = _window(frm, to)
    sensor_ids = _parse_ids(ids)
    data = _store(request).series(sensor_ids, frm, to, int(points))
    return {
        "from": frm,
        "to": to,
        "series": [
            {
                "id": sensor_id,
                "points": [
                    [int(ts), float(vmin), float(vmax), float(vavg)]
                    for ts, vmin, vmax, vavg in data.get(sensor_id, [])
                ],
            }
            for sensor_id in sensor_ids
        ],
    }


@router.get("/api/summary")
def get_summary(
    request: Request,
    frm: int | None = Query(default=None, alias="from"),
    to: int | None = Query(default=None),
    bins: int = 300,
) -> dict:
    frm, to = _window(frm, to)
    sensors = _store(request).summary(frm, to, int(bins))
    return {"from": frm, "to": to, "sensors": sensors}


@router.get("/api/workloads")
def get_workloads(
    request: Request,
    frm: int | None = Query(default=None, alias="from"),
    to: int | None = Query(default=None),
) -> list[dict]:
    frm, to = _window(frm, to)
    return _store(request).workloads(frm, to)


@router.get("/api/unreachable")
def get_unreachable(request: Request) -> list[dict]:
    return _store(request).unreachable()


@router.get("/api/gpus")
def get_gpus(request: Request) -> list[dict]:
    """Per-card nvidia-smi detail with the slowdown reasons decoded."""
    gpus: list[dict] = []
    for row in _store(request).gpu_info():
        mask = row["throttle_mask"]
        gpus.append(
            {
                **row,
                "throttle": [] if mask is None else decode_throttle(mask),
            }
        )
    return gpus


# ---------------------------------------------------------------------------
# events and health


@router.get("/api/events")
def get_events(
    request: Request,
    frm: int | None = Query(default=None, alias="from"),
    to: int | None = Query(default=None),
    open_only: int = Query(default=0, alias="open"),
) -> list[dict]:
    frm, to = _window(frm, to)
    return _store(request).events(frm, to, open_only=bool(open_only))


@router.post("/api/events/{event_id}/ack")
def ack_event(request: Request, event_id: int) -> dict:
    _store(request).ack(int(event_id), int(time.time()))
    return {"ok": True}


@router.get("/healthz")
def healthz(request: Request) -> JSONResponse:
    """200 while every host's collector loop is alive; 503 otherwise."""
    if getattr(request.app.state, "test_mode", False):
        return JSONResponse({"ok": True})

    store, cfg = _store(request), _cfg(request)
    now = int(time.time())
    for host in cfg.hosts:
        polls = store.polls_recent(host.name, 1)
        if not polls or int(polls[0]["ts"]) < now - POLL_FRESH_S:
            return JSONResponse({"ok": False}, status_code=503)
    return JSONResponse({"ok": True})
