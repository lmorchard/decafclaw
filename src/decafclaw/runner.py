"""Top-level orchestrator — manages all subsystems as parallel asyncio tasks."""

import asyncio
import io
import logging
import os
import signal
import sys
import threading
import time
import traceback
from typing import Callable

log = logging.getLogger(__name__)

# After ``Shutdown complete`` every subsystem, MCP child, and background job is
# already stopped. What can still keep the process alive is asyncio's own
# teardown: it waits for the default executor's worker threads (up to 300s in
# Python 3.13), and interpreter exit then joins every non-daemon thread. A sync
# tool call or embedding stuck in a worker thread therefore turns a completed
# shutdown into a live-but-useless daemon that only SIGKILL removes (#1799).
SHUTDOWN_EXIT_GRACE_SECONDS = 5.0


async def _cancel_task(task, name="task"):
    """Cancel a task and wait for it to finish."""
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    log.debug(f"Stopped {name}")


async def _run_startup_recovery(manager) -> None:
    """Run the conversation recovery scan off the startup critical path (#1645).

    The HTTP listener serves while this walks the conversation tree. Turns and
    confirmation responses wait on the manager's recovery gate, which is
    opened here even when the scan fails or is cancelled, so a recovery error
    degrades to a slower first turn instead of a dead server.
    """
    try:
        await manager.startup_scan(recover_workflows=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("Startup recovery failed; continuing with transports")
    finally:
        manager.finish_startup_recovery()


async def _start_trigger_dispatcher(config, manager):
    """Start the external trigger dispatcher (#2734), or no-op when disabled.

    Returns ``(task, dispatcher)`` or ``(None, None)``. Kept out of ``run_all``
    so its branch count stays at the code-health baseline.
    """
    if not config.triggers.enabled:
        log.info("Trigger dispatcher disabled (triggers.enabled=false)")
        return None, None
    from .triggers import TriggerDispatcher

    dispatcher = TriggerDispatcher(config, manager)
    await dispatcher.startup()
    task = asyncio.create_task(dispatcher.run())
    log.info("Trigger dispatcher started")
    return task, dispatcher


async def _stop_trigger_dispatcher(dispatcher) -> None:
    """Finish trigger delivery tasks at shutdown; None is a no-op."""
    if dispatcher is not None:
        await dispatcher.shutdown()


def _thread_stack_dump() -> str:
    """Format the Python stack of every live thread (diagnostics only)."""
    frames = sys._current_frames()
    chunks = []
    for thread in threading.enumerate():
        ident = thread.ident
        if ident is None:
            continue
        frame = frames.get(ident)
        if frame is None:
            continue
        stack = "".join(traceback.format_stack(frame))
        chunks.append(f"--- thread {thread.name} (daemon={thread.daemon}) ---\n{stack}")
    return "\n".join(chunks)


def _pending_tasks() -> list[asyncio.Task]:
    """Return tasks still pending in the running loop, or [] outside one."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return []
    current = asyncio.current_task(loop)
    return [task for task in asyncio.all_tasks(loop) if task is not current and not task.done()]


def log_lingering_work(*, include_threads: bool = False) -> None:
    """Log work that outlived the shutdown sequence.

    Pending asyncio tasks are always reported. Non-daemon threads are dumped
    only when ``include_threads`` is set (the exit watchdog): idle
    default-executor workers are expected to be alive until asyncio tears the
    loop down, so listing them at ``Shutdown complete`` would be noise. When
    teardown stalls, their stacks are the diagnosis. Outside a running loop
    only the thread dump is available.
    """
    pending = _pending_tasks()
    if pending:
        log.warning("Shutdown: %d asyncio task(s) still pending after shutdown", len(pending))
        for task in pending:
            buffer = io.StringIO()
            task.print_stack(file=buffer, limit=15)
            log.warning("Pending task %r:\n%s", task.get_name(), buffer.getvalue())
    if not include_threads:
        if not pending:
            log.debug("Shutdown: no lingering asyncio tasks")
        return
    non_daemon = [
        thread for thread in threading.enumerate() if thread is not threading.main_thread() and not thread.daemon
    ]
    if not non_daemon:
        log.debug("Shutdown: no non-daemon threads left")
        return
    log.warning(
        "Shutdown: %d non-daemon thread(s) still alive after shutdown: %s",
        len(non_daemon),
        ", ".join(thread.name for thread in non_daemon),
    )
    log.warning("Non-daemon thread stacks:\n%s", _thread_stack_dump())


def _flush_telemetry() -> None:
    """Flush OpenTelemetry spans; a telemetry failure must never block exit."""
    try:
        from opentelemetry import trace

        provider = trace.get_tracer_provider()
        shutdown = getattr(provider, "shutdown", None)
        if callable(shutdown):
            shutdown()
    except Exception:
        pass


def exit_process(reason: str, code: int = 0) -> None:
    """Flush logs and exit immediately.

    Only called once the graceful shutdown sequence has finished (or crashed).
    Returning through interpreter shutdown joins every non-daemon thread, so a
    worker thread stuck in a sync tool call can keep a finished daemon alive
    forever (#1799). ``os._exit`` is the only exit that cannot be blocked.
    """
    log.info("Process exiting (%s)", reason)
    _flush_telemetry()
    try:
        logging.shutdown()
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


def arm_shutdown_watchdog(grace: float = SHUTDOWN_EXIT_GRACE_SECONDS) -> None:
    """Force process exit if asyncio teardown outlives ``grace`` seconds.

    Armed by ``start_app`` through ``run_all``'s ``on_shutdown_complete`` hook,
    so tests and embedders that call ``run_all`` directly never get a timer that
    could kill their process.
    """

    def _fire() -> None:
        log.warning(
            "Shutdown teardown still running %.1fs after completion; forcing exit",
            grace,
        )
        log_lingering_work(include_threads=True)
        exit_process("shutdown teardown watchdog")

    timer = threading.Timer(grace, _fire)
    timer.daemon = True
    timer.start()


def _wire_reflection_metrics(app_ctx) -> None:
    """Wire the reflection-metrics subscriber only when the judge is enabled.

    Opt-in (#2581): the generic judge was retired from the default path
    (#2580), so the subscriber is mounted only when ``reflection.enabled`` —
    a default run writes zero rows. ``telemetry.reflection_metrics_enabled``
    stays the operator's kill switch for the sidecar itself.
    """
    config = app_ctx.config
    if not (config.telemetry.reflection_metrics_enabled and config.reflection.enabled):
        return
    from .reflection_metrics import make_reflection_metrics_subscriber

    app_ctx.event_bus.subscribe(make_reflection_metrics_subscriber(config))
    log.info("Telemetry: reflection-metrics subscriber active (%s)", config.telemetry.reflection_metrics_path)


async def run_all(app_ctx, *, on_shutdown_complete: Callable[[], None] | None = None):
    """Run all subsystems: MCP, HTTP server, Mattermost, schedules.

    This is the main entry point for server mode (Mattermost and/or HTTP).
    Subsystems are started as parallel asyncio tasks and shut down gracefully
    on SIGTERM/SIGINT.

    ``on_shutdown_complete`` runs after the graceful sequence finishes and
    ``Shutdown complete`` is logged, while asyncio is about to tear down the
    loop. ``start_app`` uses it to arm the process-exit watchdog (#1799).
    """
    from . import state
    from .mcp_client import init_mcp, shutdown_mcp
    from .run_mode import global_run_mode

    config = app_ctx.config

    # Announce before anything else starts, so an observer knows a startup is
    # underway rather than inferring one from a refused connection.
    state.announce("starting")

    # Graceful shutdown support
    shutdown_event = asyncio.Event()

    from .restart import RestartCoordinator

    restart_coordinator = RestartCoordinator(
        shutdown_event,
        event_bus=app_ctx.event_bus,
        config=config,
        # The systemd unit's TimeoutStopSec is derived from this same value
        # (#1800), so a full drain always fits inside the stop budget.
        max_wait_seconds=config.restart.on_idle_max_wait_sec,
    )
    app_ctx.restart_coordinator = restart_coordinator

    def _signal_handler():
        log.info("Shutdown signal received, finishing in-flight turns...")
        # Announced before the event is set: the drain has not begun yet, so
        # this instant is the true start of the stop for stop_s purposes.
        state.announce("stopping", reason="signal")
        shutdown_event.set()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _signal_handler)

    # Wire telemetry subscribers (measurement only, fail-open) early so
    # they capture startup events (e.g. MCP connections).
    if config.audit_log.enabled:
        from .audit_log import make_audit_log_subscriber

        app_ctx.event_bus.subscribe(make_audit_log_subscriber(config))
        log.info("Audit log subscriber active (%s)", config.audit_log.path)
    if config.telemetry.tool_usage_enabled:
        from .tool_telemetry import make_tool_telemetry_subscriber

        app_ctx.event_bus.subscribe(make_tool_telemetry_subscriber(config))
        log.info("Telemetry: tool-usage subscriber active (%s)", config.telemetry.tool_usage_path)
    _wire_reflection_metrics(app_ctx)
    if config.telemetry.loop_breaker_enabled:
        from .loop_breaker_telemetry import make_loop_breaker_subscriber

        app_ctx.event_bus.subscribe(make_loop_breaker_subscriber(config))
        log.info("Telemetry: loop-breaker subscriber active (%s)", config.telemetry.loop_breaker_path)
    if config.telemetry.retrieval_enabled:
        from .retrieval_telemetry import make_retrieval_telemetry_subscriber

        app_ctx.event_bus.subscribe(make_retrieval_telemetry_subscriber(config))
        log.info("Telemetry: retrieval subscriber active (%s)", config.telemetry.retrieval_path)
    if config.telemetry.metrics_enabled:
        from .metrics import make_metrics_subscriber

        app_ctx.event_bus.subscribe(make_metrics_subscriber())
        log.info("Metrics: Prometheus subscriber active (in-memory, scrape /metrics)")

    # Init runtime extensions (lifecycle hooks)
    from .extensions import init_extensions

    app_ctx.extension_manager = init_extensions(config, app_ctx.event_bus)

    # Init MCP servers (shared across all subsystems)
    await init_mcp(config, event_bus=app_ctx.event_bus)

    http_task = None
    mattermost_task = None
    schedule_task = None
    config_watcher_task = None
    discovery_task = None
    recovery_task = None
    trigger_task = None
    trigger_dispatcher = None

    try:
        startup_started = time.monotonic()

        # Create conversation manager (shared across web + future transports)
        from .conversation_manager import ConversationManager
        from .widget_input import register_widget_handler

        manager = ConversationManager(
            config,
            app_ctx.event_bus,
            extension_manager=app_ctx.extension_manager,
            restart_coordinator=restart_coordinator,
        )
        restart_coordinator.set_manager(manager)
        app_ctx.manager = manager
        register_widget_handler(manager.confirmation_registry)
        # Idle auto-compaction sweep (#2736): opt-in via
        # ``compaction.idle_timeout_sec > 0``; ``start()`` is a no-op when
        # disabled. Stopped by ``manager.shutdown()`` below.
        manager.idle_compaction.start()
        # Ephemeral idle-TTL sweep (#2798): drops ephemeral conversations
        # that have seen no activity for EPHEMERAL_IDLE_TTL_SEC. Stopped by
        # ``manager.shutdown()`` below.
        manager.start_ephemeral_sweep()
        log.info("Startup phase: ConversationManager created in %.3fs", time.monotonic() - startup_started)

        # Startup recovery walks every conversation directory. Run it in the
        # background so uvicorn serves immediately (#1645); the manager's
        # recovery gate holds turns and confirmation responses until the
        # scan's reads finish.
        manager.begin_startup_recovery()
        recovery_task = asyncio.create_task(_run_startup_recovery(manager))

        # Start workspace index background refresh loop (server startup refresh)
        from .workspace_index import start_workspace_index_loop

        start_workspace_index_loop(config)

        # Start HTTP server (button callbacks + web gateway)
        if config.http.enabled:
            from .http_server import run_http_server

            http_task = asyncio.create_task(
                run_http_server(config, app_ctx.event_bus, app_ctx=app_ctx, manager=manager)
            )
            log.info(
                "Startup phase: HTTP listener task started in %.3fs (recovery continues in background)",
                time.monotonic() - startup_started,
            )
            log.info(f"HTTP server enabled on {config.http.host}:{config.http.port}")

        # Start Mattermost client (skipped when disabled — lets the web gateway
        # run standalone without connecting to Mattermost, e.g. for the decafclaw client)
        mm_active = bool(config.mattermost.enabled and config.mattermost.url and config.mattermost.token)
        mm_client = None
        if mm_active:
            from .mattermost import MattermostClient

            mm_client = MattermostClient(config)
            manager.mm_client = mm_client
            mattermost_task = asyncio.create_task(mm_client.run(app_ctx, shutdown_event, manager=manager))
            log.info("Mattermost client starting")

        # Wire notification channel adapters. Each adapter subscribes to
        # the event bus for `notification_created` events. Per-channel
        # guards + subscribe calls live in the notification_channels
        # package so adding a new channel doesn't touch this file.
        from .notification_channels import init_notification_channels

        init_notification_channels(
            config,
            app_ctx.event_bus,
            mm_client=mm_client,
        )

        # Wire the persistent backlink index (#197 Phase 4): incrementally
        # updates {workspace}/backlinks.json on every vault_changed event
        # instead of brute-force rescanning the vault on each query.
        # Fail-open — never propagates into the publishing turn.
        from .backlinks import make_backlinks_subscriber

        app_ctx.event_bus.subscribe(make_backlinks_subscriber(config))

        from .workspace_index import make_workspace_index_subscriber

        app_ctx.event_bus.subscribe(make_workspace_index_subscriber(config))

        # Start schedule timer (global off switch: config.schedules.enabled, #957)
        if config.schedules.enabled:
            from .schedules import run_schedule_timer

            schedule_task = asyncio.create_task(run_schedule_timer(config, app_ctx.event_bus, manager, shutdown_event))
            log.info("Schedule timer started")
        else:
            log.info("Schedule timer disabled (schedules.enabled=false)")

        # Start the external trigger dispatcher (#2734): claims durable
        # queue deliveries (CLI/webhook) and enqueues WAKE turns. Off switch:
        # config.triggers.enabled. Deliveries left inflight at shutdown stay
        # on disk and recover on the next startup.
        trigger_task, trigger_dispatcher = await _start_trigger_dispatcher(config, manager)

        # Start config change watcher (#149): apply safe sections in place,
        # restart for unsafe ones.
        from .config_watcher import config_change_watcher

        config_watcher_task = asyncio.create_task(config_change_watcher(app_ctx, shutdown_event))
        log.info("Config change watcher started")

        # Kick off model discovery (#1211): on-demand only (startup +
        # explicit refresh, never polled). Fail-open — a gateway outage
        # leaves the cached catalog in place. Tracked so shutdown can
        # cancel it cleanly instead of leaking a pending task.
        from .model_catalog import startup_discovery

        discovery_task = asyncio.create_task(startup_discovery(config, app_ctx.event_bus))

        # Resume pending scheduled wake timers now that transports are listening (#1119 review)
        await manager.startup_scan_scheduled_wakes()
        await manager.startup_scan_file_watches()
        await manager.startup_scan_calendar()

        # Resume post-restart conversation wakes after transports are up (#1554)
        await manager.startup_scan_restart_wakes()

        log.info("Startup phase: transports ready in %.3fs", time.monotonic() - startup_started)
        state.announce_ready(run_mode=global_run_mode(config).value)

        # Wait for shutdown
        await shutdown_event.wait()

    finally:
        log.info("Shutting down...")

        # The on-idle drain task has nothing left to decide once shutdown is
        # running; stop it so it cannot outlive the sequence (#1799).
        await restart_coordinator.stop_drain()

        # Stop subsystems in reverse order
        await _cancel_task(discovery_task, "model discovery")
        await _cancel_task(config_watcher_task, "config watcher")
        await _cancel_task(schedule_task, "schedule timer")
        await _cancel_task(trigger_task, "trigger dispatcher")

        # Give startup recovery a moment to finish its in-flight drain; a
        # cancel between popping an inbox turn and starting it would lose
        # that turn (#1645).
        if recovery_task is not None and not recovery_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(recovery_task), timeout=5)
            except asyncio.TimeoutError:
                log.warning("Startup recovery still running at shutdown; cancelling")
            except asyncio.CancelledError:
                pass
            if not recovery_task.done():
                await _cancel_task(recovery_task, "startup recovery")

        # Graceful HTTP server shutdown (avoids uvicorn CancelledError tracebacks)
        if http_task:
            from .http_server import shutdown_http_server

            await shutdown_http_server()
            try:
                await asyncio.wait_for(http_task, timeout=5)
            except asyncio.TimeoutError:
                log.warning("HTTP server shutdown timed out, cancelling")
                await _cancel_task(http_task, "HTTP server")
            except asyncio.CancelledError:
                pass

        # Mattermost handles its own in-flight task cleanup
        if mattermost_task:
            # Signal shutdown and wait for it to finish
            shutdown_event.set()
            try:
                await asyncio.wait_for(mattermost_task, timeout=15)
            except asyncio.TimeoutError:
                log.warning("Mattermost shutdown timed out, cancelling")
                await _cancel_task(mattermost_task, "Mattermost")
            except asyncio.CancelledError:
                pass

        # Wait for in-flight agent turns managed by the conversation manager
        await manager.shutdown()

        # Trigger delivery tasks resolve with the turns they enqueue; give
        # them a moment to finish, then cancel. Cancelled deliveries stay
        # inflight on disk and recover on next startup (#2734).
        await _stop_trigger_dispatcher(trigger_dispatcher)

        # Shut down skill-owned resources (e.g. background jobs) now that no
        # turn can be running, and before MCP disconnects so skills that talk
        # to MCP servers still see them connected.
        from .tools.skill_tools import shutdown_skills

        await shutdown_skills()

        # The workspace index refresh loop belongs to no other subsystem, so
        # stop it explicitly instead of leaving asyncio.run to cancel it during
        # teardown (#1799).
        from .workspace_index import shutdown_workspace_index

        await shutdown_workspace_index()

        await shutdown_mcp()
        log_lingering_work()
        state.announce_exiting(stopping_at=state.stopping_at())
        log.info("Shutdown complete")
        # The terminal claim, after teardown and immediately before the process
        # leaves. A reader that sees `exiting` but never `exited` has found a
        # process that drained but would not die — a distinct fault from a drain
        # that never finished.
        state.announce("exited")
        if on_shutdown_complete is not None:
            try:
                on_shutdown_complete()
            except Exception:
                log.exception("Shutdown completion hook failed")
