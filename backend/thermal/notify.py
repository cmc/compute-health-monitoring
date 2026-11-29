"""ntfy push delivery for warning and critical events.

One POST per event to ``{ntfy_url}/{topic}``.  The transport keeps TLS
verification on, never follows a redirect and sends the access token as a
bearer.  The ``Title`` header is latin-1 encoded (HTTP headers are byte
strings; the "·" separator is one latin-1 byte).  A 401 or 403 means the
token was refused, so push stays disabled until the process restarts.

Delivery policy from spec §6.4:

* an open of a warning or critical event pushes;
* a close pushes only for critical events;
* info events never push;
* at most one push per (rule, sensor) per 30 minutes; an open and a close
  have separate budgets so a critical recovery is not swallowed by its open.
  The throttle is kept in memory; a restart may repeat one push, which is
  preferable to a schema migration for a notification detail.

Failures are logged and retried three times (429/5xx/network).  ``Ntfy`` is
awaited by ``RulesHooks``' single sender task, not by the collector's poll
loop, so a slow server never delays a poll (spec §6.4: "they never block the
collector").
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

import httpx

from .config import NotifyCfg

log = logging.getLogger(__name__)

RATE_LIMIT_S = 30 * 60
CONNECT_TIMEOUT_S = 5.0
TOTAL_TIMEOUT_S = 15.0
RETRY_DELAYS = (0.5, 1.0, 2.0)

PRIORITIES = {"critical": "5", "warning": "4"}
TAGS = {"critical": "rotating_light", "warning": "warning"}

RULE_LABELS = {
    "fan_dead": "Fan dead",
    "fan_stuck": "Fan stuck",
    "fan_low_vs_normal": "Fan low vs normal",
    "fan_high_vs_normal": "Fan high vs normal",
    "gpu_hot_vs_normal": "GPU hot vs normal",
    "memjct_hot_vs_normal": "Memory junction hot vs normal",
    "gpu_abs_warn": "GPU hot (warning)",
    "gpu_abs_hot": "GPU hot (critical)",
    "memjct_abs_warn": "Memory junction hot (warning)",
    "memjct_abs_hot": "Memory junction hot (critical)",
    "host_stale": "Host stale",
    "gpu_unreachable": "GPU unreachable",
}


def rule_label(rule: str) -> str:
    return RULE_LABELS.get(rule, rule.replace("_", " ").capitalize())


class Ntfy:
    """Publish event changes to one ntfy topic.

    ``transport`` and ``sleep`` are injectable so tests never reach the
    network or wait on a backoff.
    """

    def __init__(
        self,
        cfg: NotifyCfg,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        sleep=None,
    ) -> None:
        self.cfg = cfg
        self._transport = transport
        self._sleep = sleep or asyncio.sleep
        self._client: httpx.AsyncClient | None = None
        self._last_push: dict[tuple[str, str, int | None, str], int] = {}
        self.auth_rejected = False
        self.enabled = bool(cfg.ntfy_enabled and cfg.ntfy_url and cfg.ntfy_topic)
        if self.enabled and urlsplit(cfg.ntfy_url).scheme != "https":
            log.warning("ntfy URL is not HTTPS; push notifications are disabled")
            self.enabled = False

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(TOTAL_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
                follow_redirects=False,
                transport=self._transport,
            )
        return self._client

    def _headers(self, event: dict) -> dict[str, str | bytes]:
        host = str(event.get("host") or "")
        label = rule_label(str(event.get("rule") or ""))
        title = f"{host} · {label}"
        headers: dict[str, str | bytes] = {
            "Title": title.encode("latin-1", "replace"),
            "Priority": PRIORITIES[event["severity"]],
            "Tags": f"{TAGS[event['severity']]},{host}",
        }
        dashboard = str(self.cfg.dashboard_url or "").rstrip("/")
        if dashboard and event.get("id") is not None:
            headers["Click"] = f"{dashboard}/?event={event['id']}"
        if self.cfg.ntfy_token:
            headers["Authorization"] = f"Bearer {self.cfg.ntfy_token}"
        return headers

    def _key(self, event: dict, kind: str) -> tuple[str, str, int | None, str]:
        # An open and a close each have their own 30-minute budget, so a
        # critical recovery is never swallowed by its own open push.
        return (
            str(event.get("host") or ""),
            str(event.get("rule") or ""),
            event.get("sensor_id"),
            kind,
        )

    def _throttled(self, event: dict, ts: int, kind: str) -> bool:
        last = self._last_push.get(self._key(event, kind))
        return last is not None and 0 <= ts - last < RATE_LIMIT_S

    def _remember(self, event: dict, ts: int, kind: str) -> None:
        self._last_push[self._key(event, kind)] = ts

    async def send(self, change) -> bool:
        """Push one change; returns True only when ntfy accepted it."""
        event = change.event
        severity = event.get("severity")
        if severity not in PRIORITIES:
            return False
        if change.kind == "close" and severity != "critical":
            return False
        if not self.enabled or self.auth_rejected:
            return False

        ts = (
            event.get("end_ts")
            if change.kind == "close"
            else event.get("start_ts")
        )
        ts = int(ts if ts is not None else event.get("start_ts") or 0)
        if self._throttled(event, ts, change.kind):
            return False

        url = f"{self.cfg.ntfy_url.rstrip('/')}/{self.cfg.ntfy_topic}"
        headers = self._headers(event)
        body = str(event.get("message") or "").encode("utf-8")

        result = False
        for attempt in range(len(RETRY_DELAYS) + 1):
            try:
                response = await (await self._http()).post(
                    url, content=body, headers=headers
                )
            except httpx.HTTPError as exc:
                if attempt < len(RETRY_DELAYS):
                    await self._sleep(RETRY_DELAYS[attempt])
                    continue
                log.warning("ntfy unreachable after retries: %s", exc)
                break

            status = response.status_code
            if 200 <= status < 300:
                result = True
                break
            if status in (401, 403):
                self.auth_rejected = True
                log.error(
                    "ntfy rejected the access token (%s); push disabled until "
                    "restart",
                    status,
                )
                break
            if status in (408, 429) or status >= 500:
                if attempt < len(RETRY_DELAYS):
                    await self._sleep(RETRY_DELAYS[attempt])
                    continue
                log.warning("ntfy returned %s after retries", status)
                break
            log.warning("ntfy rejected the event with HTTP %s", status)
            break

        if result:
            self._remember(event, ts, change.kind)
        return result

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
