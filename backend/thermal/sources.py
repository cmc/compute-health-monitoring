"""Polling sources: a persistent SSH connection and the local IPMI fallback.

The collector runs on a LAN, so ``SshSource`` skips host-key verification
(``known_hosts=None``): the hosts are addressed by their private addresses and
the key is mounted read-only from the operator's config. Reconnects use a
5 s -> 120 s exponential backoff; the collector's 15 s cadence naturally spaces
the attempts out.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import asyncssh

from .config import BmcCfg, HostCfg

log = logging.getLogger(__name__)

RECONNECT_MIN_S = 5.0
RECONNECT_MAX_S = 120.0
SSH_TIMEOUT_S = 8.0


class SshSource:
    """One persistent asyncssh connection per host, reconnected with backoff."""

    def __init__(
        self,
        host: HostCfg,
        *,
        timeout: float = SSH_TIMEOUT_S,
        connect=None,
        clock=None,
    ):
        self.host = host
        self.timeout = float(timeout)
        # Injectable for tests; production uses asyncssh and the real clock.
        # Resolved at call time, so monkeypatching asyncssh or time still works.
        self._connect = connect
        self._clock = clock
        self._conn = None
        self._backoff = RECONNECT_MIN_S
        self._retry_at = 0.0
        self._last_error: BaseException | None = None
        self._lock = asyncio.Lock()

    def close(self) -> None:
        """Drop the connection; the next run() connects again."""
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - best effort on shutdown
                pass

    def _drop(self, conn) -> None:
        if self._conn is conn:
            self._conn = None
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - a broken connection may fail to close
            pass

    async def _connection(self, timeout: float):
        conn = self._conn
        if conn is not None and not conn.is_closed():
            return conn
        if conn is not None:
            self._conn = None

        now = self._clock() if self._clock is not None else time.monotonic()
        if now < self._retry_at:
            raise ConnectionError(
                "ssh reconnect backoff: "
                f"{type(self._last_error).__name__}: {self._last_error}"
            )

        connect = self._connect or asyncssh.connect
        try:
            async with asyncio.timeout(timeout):
                conn = await connect(
                    self.host.ssh_host,
                    username=self.host.ssh_user,
                    client_keys=[self.host.ssh_key],
                    known_hosts=None,
                    connect_timeout=timeout,
                )
        except Exception as exc:
            self._last_error = exc
            self._retry_at = now + self._backoff
            self._backoff = min(self._backoff * 2, RECONNECT_MAX_S)
            raise
        else:
            self._conn = conn
            self._backoff = RECONNECT_MIN_S
            self._retry_at = 0.0
            self._last_error = None
            return conn

    async def run(
        self, cmd: str, timeout: float | None = None
    ) -> tuple[int, str, str]:
        """Run one command; raise when SSH itself fails or times out."""
        timeout = self.timeout if timeout is None else float(timeout)
        async with self._lock:
            conn = await self._connection(timeout)
            try:
                result = await conn.run(cmd, timeout=timeout, check=False)
            except Exception:
                self._drop(conn)
                raise
            return (
                int(result.exit_status or 0),
                result.stdout or "",
                result.stderr or "",
            )


class BmcSource:
    """The LAN BMC fallback: ``ipmitool -I lanplus ... sensor`` locally.

    ``-E`` reads the password from the ``IPMI_PASSWORD`` environment variable;
    the host config only names the variable (``password_env``) so no secret
    lives in the repository.
    """

    def __init__(self, bmc: BmcCfg, *, timeout: float = SSH_TIMEOUT_S):
        self.bmc = bmc
        self.timeout = float(timeout)

    def _argv(self) -> list[str]:
        return [
            "ipmitool",
            "-I",
            "lanplus",
            "-H",
            self.bmc.host,
            "-U",
            self.bmc.user,
            "-E",
            "sensor",
        ]

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.bmc.password_env:
            password = os.environ.get(self.bmc.password_env)
            if password is not None:
                env["IPMI_PASSWORD"] = password
        return env

    async def run(
        self, cmd: str | None = None, timeout: float | None = None
    ) -> tuple[int, str, str]:
        """Run the fixed sensor command; ``cmd`` is accepted for source parity."""
        timeout = self.timeout if timeout is None else float(timeout)
        proc = await asyncio.create_subprocess_exec(
            *self._argv(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except (asyncio.TimeoutError, TimeoutError):
            proc.kill()
            await proc.wait()
            raise TimeoutError(
                f"ipmitool -H {self.bmc.host} timed out after {timeout:.0f}s"
            ) from None
        return (
            int(proc.returncode or 0),
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace"),
        )
