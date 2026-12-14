"""System tray icon and menu controller using pystray."""

from __future__ import annotations

import logging
from typing import Callable, Optional

import pystray
from PIL import Image

from config import APP_NAME, DISPLAY_NAME, resource_path

logger = logging.getLogger(APP_NAME + ".tray")


class TrayController:
    """Manages the Windows notification-area (system tray) icon and actions."""

    def __init__(
        self,
        *,
        on_open_dashboard: Callable[[], None],
        on_copy_link: Callable[[], None],
        on_show_qr: Callable[[], None],
        on_toggle_pause: Callable[[], None],
        on_stop_stream: Callable[[], None],
        on_open_logs: Callable[[], None],
        on_open_data: Callable[[], None],
        on_quit: Callable[[], None],
        is_paused: Callable[[], bool],
        has_media: Callable[[], bool],
    ) -> None:
        self._on_open_dashboard = on_open_dashboard
        self._on_copy_link = on_copy_link
        self._on_show_qr = on_show_qr
        self._on_toggle_pause = on_toggle_pause
        self._on_stop_stream = on_stop_stream
        self._on_open_logs = on_open_logs
        self._on_open_data = on_open_data
        self._on_quit = on_quit
        self._is_paused = is_paused
        self._has_media = has_media
        self.icon: Optional[pystray.Icon] = None

    def _load_image(self) -> Image.Image:
        for rel in ("assets/icon.png", "assets/icon.ico"):
            p = resource_path(rel)
            if p.exists():
                with Image.open(p) as im:
                    return im.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
        return Image.new("RGB", (64, 64), (17, 24, 39))

    def start(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem(
                "Open dashboard",
                lambda icon, item: self._on_open_dashboard(),
                default=True,
            ),
            pystray.MenuItem("Copy link", lambda icon, item: self._on_copy_link()),
            pystray.MenuItem("Show QR", lambda icon, item: self._on_show_qr()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                lambda item: "Resume" if self._is_paused() else "Pause",
                lambda icon, item: self._on_toggle_pause(),
                enabled=lambda item: self._has_media(),
            ),
            pystray.MenuItem(
                "Stop stream",
                lambda icon, item: self._on_stop_stream(),
                enabled=lambda item: self._has_media(),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open data folder", lambda icon, item: self._on_open_data()),
            pystray.MenuItem("Open logs folder", lambda icon, item: self._on_open_logs()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda icon, item: self._on_quit()),
        )
        self.icon = pystray.Icon(
            APP_NAME,
            self._load_image(),
            DISPLAY_NAME,
            menu,
        )
        try:
            self.icon.run_detached()
        except Exception as exc:
            logger.warning("Failed starting tray icon: %s", exc)
            self.icon = None

    def notify(self, title: str, message: str) -> None:
        if self.icon is None:
            return
        try:
            self.icon.notify(message, title)
        except Exception as exc:
            logger.debug("Tray notify skipped: %s", exc)

    def stop(self) -> None:
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
            self.icon = None
