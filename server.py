"""Entry point for WatchTogether (desktop GUI by default, or --headless server)."""

from __future__ import annotations

import argparse
import asyncio
import multiprocessing
import signal
import sys
import threading
import traceback
from pathlib import Path
from typing import Any

from admin_api import AppContext
from config import APP_NAME, DISPLAY_NAME, AppConfig, get_data_dir, setup_logging
from media import resolve_launch_media_args
from winutils import SingleInstanceGuard, show_error_dialog


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=f"{DISPLAY_NAME} streaming server")
    parser.add_argument("--headless", action="store_true", help="Run server without desktop window")
    parser.add_argument("--minimized", action="store_true", help="Start minimized to system tray")
    parser.add_argument("--port", type=int, default=None, help="Override viewer HTTP port")
    parser.add_argument(
        "--no-single-instance",
        action="store_true",
        help="Allow multiple instances (primarily for testing)",
    )
    parser.add_argument("files", nargs="*", help="Optional media files to queue on launch")
    parsed, _unknown = parser.parse_known_args(argv)
    return parsed


def _install_exception_hooks(logger: Any, headless: bool) -> None:
    def _sys_hook(exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            return
        tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
        logger.critical("Uncaught exception:\n%s", tb)
        if not headless:
            show_error_dialog(
                f"{DISPLAY_NAME} Error",
                f"An unexpected error occurred:\n\n{exc_val}\n\nDetails were saved to the log file.",
            )

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        tb = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
        logger.error("Uncaught thread exception in %s:\n%s", args.thread, tb)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


async def _run_headless(
    config: AppConfig,
    data_dir: Path,
    log_store: Any,
    initial_files: list[str],
) -> None:
    loop = asyncio.get_running_loop()
    ctx = AppContext(config, data_dir, log_store, loop)
    await ctx.start()
    if initial_files:
        await ctx.add_media_paths(initial_files, autoplay=True)

    snap = ctx.net_monitor.snapshot()
    print(f"Viewer URL : {snap['share_url']}", flush=True)
    print(f"Admin URL  : http://127.0.0.1:{ctx.admin_port}/?token={ctx.admin_token}", flush=True)
    if ctx.viewer_port_error:
        print(f"WARNING    : {ctx.viewer_port_error}", flush=True)

    stop_ev = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_ev.set)
        except NotImplementedError:
            pass

    try:
        await stop_ev.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await ctx.stop()


def main() -> int:
    multiprocessing.freeze_support()
    args = _parse_args(sys.argv[1:])

    data_dir = get_data_dir()

    guard: SingleInstanceGuard | None = None
    if not args.headless and not args.no_single_instance:
        guard = SingleInstanceGuard(data_dir)
        if not guard.acquire(sys.argv[1:]):
            return 0

    logger, log_store = setup_logging(data_dir)
    _install_exception_hooks(logger, args.headless)

    config = AppConfig.load(data_dir)
    if args.port is not None:
        config.port = max(1, min(int(args.port), 65535))

    media_files = resolve_launch_media_args(args.files)

    if args.headless:
        try:
            asyncio.run(_run_headless(config, data_dir, log_store, media_files))
        except KeyboardInterrupt:
            pass
        return 0

    from app import DesktopShell

    shell = DesktopShell(
        config=config,
        data_dir=data_dir,
        log_store=log_store,
        single_instance=guard,
        minimized=args.minimized,
        initial_files=media_files,
    )
    shell.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
