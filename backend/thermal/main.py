"""Application entrypoint: config, logging, lifespan and uvicorn.

``create_app`` builds the FastAPI app around a config and a store. The
startup lifespan launches the per-host collector and the periodic jobs
(rollup every 60 s; retention and baselines every 3600 s). With
``THERMAL_DISABLE_COLLECTOR=1`` (tests) neither collector task runs and
``/healthz`` reports ok without stored polls.

``create_app`` builds one :class:`thermal.rules.RulesHooks` per app (rules,
baselines and ntfy) and stores it as ``app.state.hooks`` — the single
reference the collector hook and the jobs loop read. Tests may inject a
different ``hooks_factory``.
"""

from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from .api import router
from .collector import run_collector
from .config import Config, load_config
from .rules import RulesHooks
from .store import Store

DEFAULT_CONFIG_PATH = "/app/config/hosts.yaml"
DEFAULT_STATIC_DIR = "/app/static"
LOG_PATH = "/data/logs/thermal.log"

ROLLUP_EVERY_S = 60
HOURLY_EVERY_TICKS = 60  # 60 * 60 s = 3600 s

log = logging.getLogger(__name__)
_logging_configured = False


class Hooks:
    """A no-op hook implementation kept for tests and small deployments.

    ``create_app`` now defaults to :class:`thermal.rules.RulesHooks`.
    """

    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store

    async def after_poll(self, host: str, ts: int) -> None:
        log.debug("poll hook: %s @ %s (no rules)", host, ts)

    def recompute_baselines(self, now: int) -> None:
        log.debug("baseline hook @ %s (no baselines)", now)


def config_path() -> str:
    return os.environ.get("THERMAL_CONFIG") or DEFAULT_CONFIG_PATH


def database_path(cfg: Config) -> str:
    """``THERMAL_DB`` overrides the config (tests use a temp file)."""
    return os.environ.get("THERMAL_DB") or cfg.db_path


def collector_disabled() -> bool:
    return os.environ.get("THERMAL_DISABLE_COLLECTOR") == "1"


def static_dir() -> Path:
    return Path(os.environ.get("STATIC_DIR") or DEFAULT_STATIC_DIR)


def configure_logging() -> None:
    """stdout plus a daily-rotated file; fall back to stdout when unavailable."""
    global _logging_configured
    if _logging_configured:
        return
    _logging_configured = True

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    stdout = logging.StreamHandler(sys.stdout)
    stdout.setFormatter(formatter)
    root.addHandler(stdout)

    path = Path(LOG_PATH)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.TimedRotatingFileHandler(
            path, when="midnight", backupCount=30, encoding="utf-8"
        )
    except OSError as exc:  # /data is not writable on a dev machine
        log.warning("file logging disabled (%s): %s", path, exc)
        return

    handler.setFormatter(formatter)
    root.addHandler(handler)


async def jobs_loop(
    cfg: Config,
    store: Store,
    hooks: Hooks,
    *,
    clock=time.time,
    sleep=asyncio.sleep,
) -> None:
    """Rollup every 60 s; retention and baselines every 3600 s.

    The synchronous SQLite jobs run in a worker thread so they never stall
    the collector's event loop (and therefore ``/healthz``).
    """
    ticks = 0
    while True:
        now = int(clock())
        try:
            await asyncio.to_thread(store.rollup, now)
        except Exception:  # noqa: BLE001 - a failed job must not stop the loop
            log.exception("rollup failed")

        if ticks == 0:
            try:
                await asyncio.to_thread(store.retention, now, cfg.retention_days)
            except Exception:  # noqa: BLE001
                log.exception("retention failed")
            try:
                await asyncio.to_thread(hooks.recompute_baselines, now)
            except Exception:  # noqa: BLE001
                log.exception("baseline recompute failed")

        ticks = (ticks + 1) % HOURLY_EVERY_TICKS
        await sleep(ROLLUP_EVERY_S)


def add_static_routes(app: FastAPI, directory: Path) -> None:
    """Serve the built SPA, with index.html as the fallback for client routes."""
    root = directory.resolve()
    index = root / "index.html"
    log.info("serving static files from %s", root)

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404)

        if full_path:
            candidate = (root / full_path).resolve()
            if root in candidate.parents:
                if candidate.is_file():
                    return FileResponse(candidate)
                if candidate.is_dir():
                    raise HTTPException(status_code=404)

        if index.is_file():
            return FileResponse(index)
        raise HTTPException(status_code=404)


def create_app(
    cfg: Config | None = None,
    store: Store | None = None,
    *,
    run_collector_task: bool | None = None,
    hooks_factory: Callable[[Config, Store], Hooks] = RulesHooks,
) -> FastAPI:
    """Build the app; inject ``cfg``/``store``/``hooks_factory`` for tests.

    ``run_collector_task`` defaults to the environment: false when
    ``THERMAL_DISABLE_COLLECTOR=1``. Tests may also skip the task while still
    letting ``/healthz`` inspect stored polls. ``hooks_factory(cfg, store)``
    builds the single hook object (``app.state.hooks``) that Task 5 replaces.
    """
    configure_logging()
    cfg = cfg if cfg is not None else load_config(config_path())
    owned_store = store is None
    store = store if store is not None else Store(database_path(cfg))
    start_collector = (
        not collector_disabled()
        if run_collector_task is None
        else bool(run_collector_task)
    )
    test_mode = collector_disabled()
    hooks = hooks_factory(cfg, store)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks: list[asyncio.Task] = []
        if start_collector:
            tasks.append(
                asyncio.create_task(
                    run_collector(cfg, store, app.state.on_poll), name="collector"
                )
            )
        tasks.append(
            asyncio.create_task(
                jobs_loop(cfg, store, app.state.hooks), name="jobs"
            )
        )
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            close_hooks = getattr(app.state.hooks, "aclose", None)
            if close_hooks is not None:
                try:
                    await close_hooks()
                except Exception:  # noqa: BLE001 - shutdown is best effort
                    log.exception("hook shutdown failed")
            if owned_store:
                store.close()

    app = FastAPI(title="Thermal dashboard", lifespan=lifespan)
    app.state.cfg = cfg
    app.state.store = store
    app.state.hooks = hooks
    app.state.test_mode = test_mode
    app.state.collector_enabled = start_collector

    async def on_poll(host: str, ts: int) -> None:
        """The collector hook; it reads the app's hook object each poll."""
        await app.state.hooks.after_poll(host, ts)

    app.state.on_poll = on_poll
    app.include_router(router)

    if static_dir().is_dir():
        add_static_routes(app, static_dir())

    return app


def main() -> None:
    import uvicorn

    configure_logging()
    path = config_path()
    log.info("starting thermal dashboard (config %s)", path)
    uvicorn.run(create_app(), host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
