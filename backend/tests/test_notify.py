"""Tests for ntfy delivery, using httpx.MockTransport and a fake sleep."""

from __future__ import annotations

import httpx

from thermal.config import NotifyCfg
from thermal.notify import Ntfy
from thermal.rules import EventChange


def notify_cfg(
    *,
    enabled: bool = True,
    url: str = "https://ntfy.example",
    topic: str = "thermal",
    token: str = "secret-token",
    dashboard_url: str = "https://dash.example/",
) -> NotifyCfg:
    return NotifyCfg(
        dashboard_url=dashboard_url,
        ntfy_enabled=enabled,
        ntfy_url=url,
        ntfy_topic=topic,
        ntfy_token=token,
    )


def make_change(
    *,
    kind: str = "open",
    rule: str = "gpu_abs_hot",
    severity: str = "critical",
    host: str = "gpu-01",
    event_id: int = 7,
    sensor_id: int | None = 1,
    ts: int = 1_000,
    message: str = "GPU4 is at 91 °C (critical at 90 °C).",
) -> EventChange:
    event = {
        "id": event_id,
        "host": host,
        "sensor_id": sensor_id,
        "rule": rule,
        "severity": severity,
        "message": message,
        "start_ts": ts,
        "end_ts": ts if kind == "close" else None,
        "last_value": 91.0,
        "acked_at": None,
    }
    return EventChange(kind, event)


class Recorder:
    def __init__(self, responses):
        self.requests: list[httpx.Request] = []
        self.responses = list(responses)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.responses.pop(0) if self.responses else httpx.Response(200)
        return response


def make_sleep(delays: list[float] | None = None):
    async def sleep(delay: float) -> None:
        if delays is not None:
            delays.append(delay)

    return sleep


# ---------------------------------------------------------------------------


async def test_headers_and_priority():
    recorder = Recorder([httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(),
        transport=httpx.MockTransport(recorder),
        sleep=make_sleep(),
    )

    assert await ntfy.send(make_change()) is True

    (request,) = recorder.requests
    assert str(request.url) == "https://ntfy.example/thermal"
    assert request.method == "POST"
    # The middle dot is carried as one latin-1 byte, not UTF-8.
    assert request.headers["Title"] == "gpu-01 · GPU hot (critical)"
    assert (
        request.headers["Title"].encode("latin-1")
        == b"gpu-01 \xb7 GPU hot (critical)"
    )
    assert request.headers["Priority"] == "5"
    assert request.headers["Tags"] == "rotating_light,gpu-01"
    assert request.headers["Click"] == "https://dash.example/?event=7"
    assert request.headers["Authorization"] == "Bearer secret-token"
    assert request.content.decode("utf-8") == "GPU4 is at 91 °C (critical at 90 °C)."


async def test_warning_priority():
    recorder = Recorder([httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(), transport=httpx.MockTransport(recorder), sleep=make_sleep()
    )

    assert await ntfy.send(
        make_change(rule="fan_stuck", severity="warning", event_id=8)
    )

    (request,) = recorder.requests
    assert request.headers["Priority"] == "4"
    assert request.headers["Tags"] == "warning,gpu-01"
    assert request.headers["Title"] == "gpu-01 · Fan stuck"
    assert request.headers["Click"] == "https://dash.example/?event=8"


async def test_info_never_pushes():
    recorder = Recorder([httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(), transport=httpx.MockTransport(recorder), sleep=make_sleep()
    )

    assert await ntfy.send(make_change(rule="fan_high_vs_normal", severity="info")) is False
    assert recorder.requests == []


async def test_only_critical_close_pushes():
    recorder = Recorder([httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(), transport=httpx.MockTransport(recorder), sleep=make_sleep()
    )

    assert (
        await ntfy.send(make_change(kind="close", rule="fan_stuck", severity="warning"))
        is False
    )
    assert recorder.requests == []

    assert (
        await ntfy.send(make_change(kind="close", severity="critical", sensor_id=2))
        is True
    )
    assert len(recorder.requests) == 1


async def test_rate_limit_30min():
    recorder = Recorder([httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(), transport=httpx.MockTransport(recorder), sleep=make_sleep()
    )

    assert await ntfy.send(make_change(sensor_id=1, ts=1_000))
    # Same rule+sensor, 60 s later: throttled.
    assert await ntfy.send(make_change(sensor_id=1, ts=1_060)) is False
    # A different sensor has its own budget.
    assert await ntfy.send(make_change(sensor_id=2, ts=1_060))
    # 30 minutes after the first push the same key may push again.
    assert await ntfy.send(make_change(sensor_id=1, ts=1_000 + 1_800))

    assert len(recorder.requests) == 3


async def test_critical_recovery_has_its_own_throttle_budget():
    recorder = Recorder([httpx.Response(200), httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(), transport=httpx.MockTransport(recorder), sleep=make_sleep()
    )

    # Open at t, recover ten minutes later: the close must not be swallowed
    # by the open's 30-minute budget.
    assert await ntfy.send(make_change(kind="open", ts=1_000))
    assert await ntfy.send(make_change(kind="close", ts=1_600))

    assert len(recorder.requests) == 2


async def test_401_disables():
    recorder = Recorder([httpx.Response(401), httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(), transport=httpx.MockTransport(recorder), sleep=make_sleep()
    )

    assert await ntfy.send(make_change()) is False
    assert ntfy.auth_rejected is True

    # The refused token is not retried for later events.
    assert await ntfy.send(make_change(sensor_id=9, ts=2_000)) is False
    assert len(recorder.requests) == 1


async def test_retries_three_times_then_succeeds():
    recorder = Recorder(
        [httpx.Response(500), httpx.Response(429), httpx.Response(503), httpx.Response(200)]
    )
    delays: list[float] = []
    ntfy = Ntfy(
        notify_cfg(),
        transport=httpx.MockTransport(recorder),
        sleep=make_sleep(delays),
    )

    assert await ntfy.send(make_change()) is True
    assert len(recorder.requests) == 4
    assert len(delays) == 3


async def test_failed_send_does_not_start_the_throttle():
    recorder = Recorder(
        [httpx.Response(500) for _ in range(4)] + [httpx.Response(200)]
    )
    ntfy = Ntfy(
        notify_cfg(), transport=httpx.MockTransport(recorder), sleep=make_sleep()
    )

    assert await ntfy.send(make_change(ts=1_000)) is False
    # The failure must not consume the 30-minute budget.
    assert await ntfy.send(make_change(ts=1_015)) is True
    assert len(recorder.requests) == 5


async def test_disabled_config_does_not_send():
    recorder = Recorder([httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(enabled=False),
        transport=httpx.MockTransport(recorder),
        sleep=make_sleep(),
    )

    assert await ntfy.send(make_change()) is False
    assert recorder.requests == []


async def test_https_only():
    recorder = Recorder([httpx.Response(200)])
    ntfy = Ntfy(
        notify_cfg(url="http://ntfy.example"),
        transport=httpx.MockTransport(recorder),
        sleep=make_sleep(),
    )

    assert await ntfy.send(make_change()) is False
    assert recorder.requests == []


async def test_network_error_is_retried_and_does_not_raise():
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("down", request=request)

    ntfy = Ntfy(
        notify_cfg(),
        transport=httpx.MockTransport(handler),
        sleep=make_sleep(),
    )

    assert await ntfy.send(make_change()) is False
    assert calls == 4  # the first attempt plus three retries
