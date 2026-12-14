"""Entry point of the connector process (``python -m agent`` / ``python -m agent.main``).

The process is a coordinator around the **local setup/monitoring UI** (FastAPI served by
uvicorn, in-process) and the **connector runtime**, owned by
:class:`~agent.runtime.AgentController`: store -> ``connector.db`` -> closer -> §8.4 restart
re-assert -> feed client.

Start-up, in order:

1. settings (env + CWD ``.env``), logging, the DRY_RUN warning, the egress allowlist (one
   log line) and its DNS backstop (on unless ``OBSIDIO_EGRESS_DNS_BACKSTOP`` is
   false);
2. the **single-instance lock** on the store directory (exit 3 if another connector holds it);
3. the encrypted store (exit 4 if its keyfile is lost while data exists);
4. with the UI (default): the UI comes up; the runtime starts at once if setup is complete,
   otherwise after the wizard, with no restart. Headless (``OBSIDIO_UI_ENABLED=false``): the
   key must come from the environment; the runtime starts, or the process exits 1
   (incomplete configuration) or 5 (the runtime cannot start, e.g. ``connector.db`` was
   written by a newer build).

A fatal feed close (4401 / 4403 / 4426) never ends the process: the feed client stops, the
closer keeps restoring windows on time, and the state is shown in the UI and logged.
Shutdown (SIGTERM / SIGINT, or Ctrl+C on Windows) stops the feed client and the closer, then
closes ``connector.db``. A hard kill is safe: every decision is committed before it acts, and
the next start re-asserts (§8.4).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from agent.config import AgentSettings, load_settings
from agent.net import egress
from agent.runtime import AgentController
from agent.single_instance import (
    EXIT_ALREADY_RUNNING,
    AlreadyRunningError,
    SingleInstanceLock,
)
from agent.storage.encrypted_store import StoreKeyfileMissingError
from agent.ui.activity_log import LogRingBuffer, ScrubbingFormatter

logger = logging.getLogger("agent")

#: Exit code when the encrypted store cannot be opened (lost keyfile + existing data).
EXIT_STORE_UNREADABLE = 4
#: Exit code when a headless runtime cannot start (e.g. connector.db from a newer build).
EXIT_RUNTIME_FAILED = 5


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def _utf8_stderr() -> None:
    """Write the log as UTF-8 everywhere. On Windows stderr defaults to the ANSI code
    page (cp1252), which turned "—" into "?"; unencodable characters are
    escaped instead of raising."""
    reconfigure = getattr(sys.stderr, "reconfigure", None)
    if reconfigure is None:
        return
    try:
        reconfigure(encoding="utf-8", errors="backslashreplace")
    except (ValueError, OSError):  # pragma: no cover - a detached or exotic stream
        pass


def _configure_logging(settings: AgentSettings, log_buffer: LogRingBuffer) -> logging.Handler:
    level_name = os.getenv("LOG_LEVEL", settings.log_level).upper()
    level = getattr(logging, level_name, logging.INFO)
    _utf8_stderr()
    root = logging.getLogger()
    root.setLevel(level)
    # The stderr log is what operators keep and send for support, so it is scrubbed of
    # anything token-shaped too, not only the in-memory views.
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(ScrubbingFormatter(LOG_FORMAT))
    root.addHandler(stderr_handler)
    # Mirror everything into the in-memory ring buffer (sanitized; kept for support).
    log_buffer.setLevel(level)
    log_buffer.setFormatter(ScrubbingFormatter(LOG_FORMAT))
    root.addHandler(log_buffer)
    return stderr_handler


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    def _request_stop() -> None:
        if not stop.is_set():
            logger.info("shutdown signal received")
            stop.set()

    if sys.platform == "win32":
        # On Windows, asyncio's add_signal_handler isn't supported; KeyboardInterrupt
        # cancels the main task on Ctrl+C, and the finally blocks below still stop the
        # runtime cleanly.
        return

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except (NotImplementedError, RuntimeError):
            pass


async def amain() -> int:
    settings = load_settings(strict=False)
    log_buffer = LogRingBuffer()
    _configure_logging(settings, log_buffer)
    logger.info(
        "obsidio-sync-connector starting version=%s feed=%s max_window=%dmin ui=%s",
        settings.agent_version,
        settings.feed_url,
        settings.max_window_minutes,
        "on" if settings.ui_enabled else "off",
    )

    if settings.dry_run:
        logger.warning(
            "================ DRY RUN ENABLED (OBSIDIO_DRY_RUN=true, the default) "
            "================\n"
            "  Connectors read platform state but make NO change: every enable/pause is "
            "logged as 'DRY RUN: would ...'.\n"
            "  Going live is done together with Obsidio (there is no switch in the UI)."
        )

    # Single-instance guard: at most one connector process per install. Acquired here at
    # process start, before the UI or runtime come up, so even a fresh install in setup mode
    # holds it. The lock is tied to the store directory (the per-install identity) and is
    # released by the OS on process exit or death, so a hard-killed predecessor never
    # deadlocks a restart.
    lock = SingleInstanceLock(settings.store_dir)
    try:
        lock.acquire()
    except AlreadyRunningError as exc:
        logger.error("%s", exc)
        sys.stderr.write(f"FATAL: {exc}\n")
        return EXIT_ALREADY_RUNNING

    try:
        _configure_egress(settings)
        controller = AgentController(settings)

        # Open the encrypted store eagerly so a lost keyfile (existing data, missing
        # .keyfile) fails LOUDLY here rather than silently starting on an unreadable store.
        # On a fresh install this just generates the keyfile + salt.
        try:
            controller.open_store()
        except StoreKeyfileMissingError as exc:
            logger.error("%s", exc)
            sys.stderr.write(f"FATAL: {exc}\n")
            return EXIT_STORE_UNREADABLE

        stop = asyncio.Event()
        _install_signal_handlers(asyncio.get_running_loop(), stop)

        if not settings.ui_enabled:
            return await _run_headless(controller, stop)
        return await _run_with_ui(controller, settings, log_buffer, stop)
    finally:
        # Belt-and-suspenders: the OS frees the lock on exit anyway.
        lock.release()
        egress.uninstall_dns_backstop()


def _configure_egress(settings: AgentSettings) -> None:
    """Fix the egress policy, log the allowlist once, install the backstop."""
    policy = egress.configure(settings.feed_url)
    entries = egress.allowlist(policy)
    logger.info("egress allowlist: %s",
                ", ".join(f"{e.host} ({e.source})" for e in entries))
    if policy.loopback_dev:
        logger.warning(
            "egress: local test-feed mode: OBSIDIO_FEED_URL is loopback http, so loopback "
            "addresses on any port are allowed too. Never use this in production.")
    if not policy.feed_allowed:
        logger.error(
            "egress: OBSIDIO_FEED_URL is refused by the allowlist (it must be https; http is "
            "accepted only for a loopback test feed). The feed client will stop; the closer "
            "keeps restoring windows on time.")
    if settings.egress_dns_backstop:
        egress.install_dns_backstop(policy, bind=settings.ui_bind)
        logger.info("egress DNS backstop on (names outside the allowlist are refused)")
    else:
        logger.warning(
            "egress DNS backstop OFF (OBSIDIO_EGRESS_DNS_BACKSTOP=false): only the backstop "
            "is off; the allowlist still applies to every request")


async def _run_headless(controller: AgentController, stop: asyncio.Event) -> int:
    """Headless start: the configuration must be complete up front (key from the env)."""
    if not controller.runtime_ready():
        raise SystemExit(
            "FATAL: OBSIDIO_UI_ENABLED=false but the connector is not fully configured. "
            "Set OBSIDIO_FEED_API_KEY, or enable the setup UI."
        )
    if not await controller.start_runtime():
        logger.error("FATAL: runtime did not start: %s", controller.runtime_error)
        sys.stderr.write(f"FATAL: runtime did not start: {controller.runtime_error}\n")
        return EXIT_RUNTIME_FAILED
    try:
        await stop.wait()
    finally:
        await controller.stop_runtime()
        logger.info("obsidio-sync-connector stopped")
    return 0


async def _run_with_ui(
    controller: AgentController,
    settings: AgentSettings,
    log_buffer: LogRingBuffer,
    stop: asyncio.Event,
) -> int:
    """Run the local UI and (when configured) the runtime concurrently."""
    import uvicorn

    from agent.ui.server import create_app

    app = create_app(controller)
    app.state.log_buffer = log_buffer

    if controller.runtime_ready():
        if not await controller.start_runtime():
            logger.error("runtime did not start: %s (the UI stays up and shows why)",
                         controller.runtime_error)
    else:
        logger.warning(
            "connector not yet configured: open the local UI at http://%s:%d to finish setup",
            settings.ui_bind,
            settings.ui_port,
        )

    config = uvicorn.Config(
        app,
        host=settings.ui_bind,
        port=settings.ui_port,
        log_level="warning",
        log_config=None,  # keep our logging setup; don't let uvicorn reconfigure it
        access_log=False,
        lifespan="off",
        # Never let uvicorn rewrite the client address from X-Forwarded-For (its default
        # trusts 127.0.0.1). The UI decides that itself, only for OBSIDIO_UI_TRUSTED_PROXIES.
        proxy_headers=False,
        server_header=False,
    )
    server = uvicorn.Server(config)
    # uvicorn installs its own SIGINT/SIGTERM handlers in serve(); disable so this
    # coordinator owns shutdown (and so KeyboardInterrupt still propagates on Windows).
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    ui_task = asyncio.create_task(server.serve(), name="ui-server")
    logger.info("local UI listening on http://%s:%d", settings.ui_bind, settings.ui_port)

    stop_task = asyncio.create_task(stop.wait(), name="stop-watcher")
    try:
        await asyncio.wait({ui_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        server.should_exit = True
        await controller.stop_runtime()
        for task in (ui_task, stop_task):
            task.cancel()
        await asyncio.gather(ui_task, stop_task, return_exceptions=True)
        logger.info("obsidio-sync-connector stopped")
    return 0


def main() -> None:
    try:
        sys.exit(asyncio.run(amain()))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
