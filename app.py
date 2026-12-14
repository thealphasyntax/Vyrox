"""Desktop application shell powered by pywebview (Edge WebView2) and pystray."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

import webview
from webview.dom import DOMEventHandler

from admin_api import AppContext
from config import APP_NAME, DISPLAY_NAME, AppConfig, EventLogStore, resource_path
from media import resolve_launch_media_args
from tray import TrayController
from winutils import (
    SingleInstanceGuard,
    copy_to_clipboard,
    ensure_open_with_registration,
    open_folder,
    set_autostart,
    show_error_dialog,
)

logger = logging.getLogger(APP_NAME + ".app")

OPEN_FILE_FILTERS = (
    "Video files (*.mkv;*.mp4;*.avi;*.mov;*.webm;*.ts;*.m4v;*.m2ts;*.flv;*.wmv;*.mpg;*.mpeg;*.ogv;*.3gp)",
    "Audio files (*.mp3;*.aac;*.flac;*.ogg;*.opus;*.wav;*.m4a)",
    "All files (*.*)",
)


class DesktopBridge:
    """JavaScript-callable bridge exposed as window.pywebview.api."""

    def __init__(self, app_shell: "DesktopShell") -> None:
        self._shell = app_shell

    def is_dnd_supported(self) -> bool:
        return self._shell.dnd_supported

    def open_file_dialog(self) -> list[str]:
        return self._shell.open_file_dialog()

    def open_folder_dialog(self) -> str:
        return self._shell.open_folder_dialog() or ""

    def copy_text(self, text: str) -> bool:
        return copy_to_clipboard(str(text or ""))

    def minimize_window(self) -> None:
        self._shell.minimize_window()

    def toggle_maximize_window(self) -> bool:
        return self._shell.toggle_maximize_window()

    def start_window_drag(self) -> None:
        self._shell.start_window_drag()

    def close_window(self) -> None:
        self._shell.close_window()

    def quit_app(self) -> None:
        self._shell.quit_app()


class DesktopShell:
    """Coordinates pywebview main thread, background asyncio loop, and system tray."""

    def __init__(
        self,
        config: AppConfig,
        data_dir: Path,
        log_store: EventLogStore,
        single_instance: Optional[SingleInstanceGuard] = None,
        *,
        minimized: bool = False,
        initial_files: Optional[list[str]] = None,
    ) -> None:
        self.config = config
        self.data_dir = data_dir
        self.log_store = log_store
        self.single_instance = single_instance
        self.minimized = minimized
        self.initial_files = [f for f in (initial_files or []) if Path(f).is_file()]

        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.ctx: Optional[AppContext] = None
        self.window: Optional[webview.Window] = None
        self.tray: Optional[TrayController] = None

        self._ready = threading.Event()
        self._startup_error: Optional[str] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._server_thread: Optional[threading.Thread] = None
        self._quitting = False
        self._geom_timer: Optional[threading.Timer] = None
        self.dnd_supported = True

    # ---------- Background asyncio server thread ----------
    def _start_backend(self) -> None:
        self._server_thread = threading.Thread(
            target=self._run_asyncio_thread,
            name="WatchTogetherBackend",
            daemon=True,
        )
        self._server_thread.start()
        self._ready.wait(timeout=15.0)
        if self._startup_error:
            raise RuntimeError(self._startup_error)
        if self.ctx is None or not self.ctx.admin_port:
            raise RuntimeError("Backend server did not start in time.")

    def _run_asyncio_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.loop = loop

        async def _main() -> None:
            self._stop_event = asyncio.Event()
            ctx = AppContext(self.config, self.data_dir, self.log_store, loop)
            ctx.ui_hooks = {
                "open_file_dialog": self.open_file_dialog,
                "open_folder_dialog": self.open_folder_dialog,
                "save_qr_dialog": self.save_qr_dialog,
                "set_autostart": set_autostart,
                "notify": self._tray_notify,
            }
            self.ctx = ctx
            await ctx.start()
            if self.initial_files:
                await ctx.add_media_paths(self.initial_files, autoplay=True)
            self._ready.set()
            await self._stop_event.wait()
            await ctx.stop()

        try:
            loop.run_until_complete(_main())
        except Exception as exc:
            logger.exception("Backend thread crashed")
            self._startup_error = str(exc)
            self._ready.set()
        finally:
            try:
                loop.close()
            except Exception:
                pass

    def _run_coro(self, coro: Any) -> None:
        if self.loop is not None and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(coro, self.loop)

    # ---------- UI Thread Dispatch & Native Dialogs ----------
    def _invoke_ui(self, fn: Any) -> Any:
        native = getattr(self.window, "native", None) if self.window is not None else None
        if native is not None and getattr(native, "InvokeRequired", False):
            from System import Func, Type  # type: ignore[import-not-found]

            box: dict[str, Any] = {}

            def _run() -> Any:
                try:
                    box["val"] = fn()
                except BaseException as exc:
                    box["err"] = exc
                return None

            native.Invoke(Func[Type](_run))
            if "err" in box:
                raise box["err"]
            return box.get("val")
        return fn()

    def open_file_dialog(self) -> list[str]:
        if self.window is None:
            return []

        def _show() -> list[str]:
            assert self.window is not None
            res = self.window.create_file_dialog(
                webview.FileDialog.OPEN,
                allow_multiple=True,
                file_types=OPEN_FILE_FILTERS,
            )
            return [str(p) for p in res] if res else []

        return self._invoke_ui(_show)

    def open_folder_dialog(self) -> Optional[str]:
        if self.window is None:
            return None

        def _show() -> Optional[str]:
            assert self.window is not None
            res = self.window.create_file_dialog(webview.FileDialog.FOLDER)
            return str(res[0]) if res else None

        return self._invoke_ui(_show)

    def save_qr_dialog(self, fmt: str, data: bytes) -> str:
        if self.window is None:
            return ""
        ext = "png" if fmt == "png" else "svg"
        filters = ("PNG image (*.png)",) if ext == "png" else ("SVG vector (*.svg)",)

        def _show() -> Any:
            assert self.window is not None
            return self.window.create_file_dialog(
                webview.FileDialog.SAVE,
                save_filename=f"WatchTogether-QR.{ext}",
                file_types=filters,
            )

        res = self._invoke_ui(_show)
        if not res:
            return ""
        target = Path(res[0] if isinstance(res, (list, tuple)) else str(res))
        if target.suffix.lower() != f".{ext}":
            target = target.with_suffix(f".{ext}")
        target.write_bytes(data)
        return str(target)

    def _attach_close_reason_hook(self) -> None:
        if getattr(self, "_close_hook_attached", False) or self.window is None:
            return
        native = getattr(self.window, "native", None)
        if native is None:
            return

        def _attach() -> None:
            if getattr(self, "_close_hook_attached", False):
                return
            try:
                orig_handler = getattr(native, "on_closing", None)
                if orig_handler is None:
                    return

                def _wrapped_closing(sender: Any, args: Any) -> None:
                    try:
                        if str(getattr(args, "CloseReason", "UserClosing")) != "UserClosing":
                            self._quitting = True
                    except Exception:
                        pass
                    orig_handler(sender, args)

                self._winforms_closing_cb = _wrapped_closing
                native.FormClosing -= orig_handler
                native.FormClosing += self._winforms_closing_cb
                self._close_hook_attached = True
            except Exception as exc:
                logger.debug("FormClosing hook skipped: %s", exc)

        self._invoke_ui(_attach)

    def _attach_dom_drop(self) -> None:
        self._attach_close_reason_hook()
        if self.window is None:
            return
        try:
            doc = self.window.dom.document
            doc.events.drop += DOMEventHandler(
                self._on_dom_drop, prevent_default=True, stop_propagation=True
            )
            self.dnd_supported = True
        except Exception as exc:
            logger.warning("Native DOM drop handler unavailable: %s", exc)
            self.dnd_supported = False
            self._notify_ui_toast(
                "warn",
                "Drag-and-drop full paths unavailable in this WebView; use Open Files.",
            )

    def _on_dom_drop(self, event: dict[str, Any]) -> None:
        if self.ctx is None or self.loop is None:
            return
        dt = event.get("dataTransfer") or {}
        files = dt.get("files") or []
        paths = [
            str(f.get("pywebviewFullPath"))
            for f in files
            if isinstance(f, dict) and f.get("pywebviewFullPath")
        ]
        if not paths:
            if files:
                # WebView did not provide real path -> fall back cleanly to native dialog
                self._notify_ui_toast(
                    "warn",
                    "Drag-and-drop full paths unavailable here — opening native file picker.",
                )
                picked = self.open_file_dialog()
                if picked:
                    paths = picked
            if not paths:
                return

        async def _add() -> None:
            assert self.ctx is not None
            autoplay = self.ctx.broadcaster.path is None
            added, errors = await self.ctx.add_media_paths(paths, autoplay=autoplay)
            if added:
                msg = (
                    f"Loaded {added[0]['title']}"
                    if len(added) == 1
                    else f"Added {len(added)} files to playlist"
                )
                await self.ctx.broadcast_admin_event("toast", {"level": "success", "message": msg})
            for err in errors:
                name = Path(err["path"]).name or err["path"]
                await self.ctx.broadcast_admin_event(
                    "toast",
                    {"level": "error", "message": f"{name}: {err['error']}"},
                )

        self._run_coro(_add())

    def _notify_ui_toast(self, level: str, message: str) -> None:
        if self.ctx is not None:
            self._run_coro(
                self.ctx.broadcast_admin_event("toast", {"level": level, "message": message})
            )

    # ---------- Window management, tray, single instance ----------
    def set_fullscreen(self, enabled: Optional[bool] = None) -> bool:
        """Toggle or explicitly set native WebView2 desktop fullscreen state."""
        win = self.window
        if win is None:
            return False
        cur = bool(getattr(self, "_is_fullscreen", False))
        target = (not cur) if enabled is None else bool(enabled)
        if target == cur:
            return cur

        def _apply() -> None:
            try:
                win.toggle_fullscreen()
                self._is_fullscreen = target
            except Exception as exc:
                logger.debug("toggle_fullscreen failed: %s", exc)
                self._is_fullscreen = cur

        self._invoke_ui(_apply)
        return bool(getattr(self, "_is_fullscreen", target))

    def minimize_window(self) -> None:
        win = self.window
        if win is not None:
            self._invoke_ui(lambda: win.minimize())

    def start_window_drag(self) -> None:
        """Initiate smooth native Win32 DWM titlebar drag without JS mousemove IPC."""
        win = self.window
        if win is None or getattr(self, "_is_fullscreen", False):
            return
        native = getattr(win, "native", None)
        if native is None:
            return

        def _begin() -> None:
            try:
                import ctypes
                from ctypes import wintypes

                user32 = ctypes.windll.user32
                if not (user32.GetAsyncKeyState(0x01) & 0x8000):
                    return
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                hwnd = int(native.Handle.ToInt64())
                lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
                user32.ReleaseCapture()
                user32.PostMessageW(hwnd, 0x00A1, 2, lparam)  # WM_NCLBUTTONDOWN, HTCAPTION
            except Exception as exc:
                logger.debug("Native window drag skipped: %s", exc)

        self._invoke_ui(_begin)

    def toggle_maximize_window(self) -> bool:
        win = self.window
        if win is None:
            return False
        cur = bool(getattr(self, "_is_maximized", False))

        def _toggle() -> None:
            nonlocal cur
            try:
                native = getattr(win, "native", None)
                if native is not None:
                    from System.Windows.Forms import FormWindowState  # type: ignore[import-not-found]

                    is_max = native.WindowState == FormWindowState.Maximized
                    native.WindowState = (
                        FormWindowState.Normal if is_max else FormWindowState.Maximized
                    )
                    self._is_maximized = not is_max
                    cur = self._is_maximized
                    return
            except Exception:
                pass
            try:
                if cur:
                    win.restore()
                else:
                    win.maximize()
                self._is_maximized = not cur
                cur = self._is_maximized
            except Exception:
                pass

        self._invoke_ui(_toggle)
        return cur

    def close_window(self) -> None:
        win = self.window
        if win is None:
            return

        def _close() -> None:
            if self._on_closing() is False:
                return
            try:
                win.destroy()
            except Exception:
                pass

        self._invoke_ui(_close)

    def show_dashboard(self) -> None:
        win = self.window
        if win is None:
            return

        def _show() -> None:
            try:
                win.show()
                win.restore()
            except Exception:
                pass

        self._invoke_ui(_show)

    def copy_share_link(self) -> None:
        if self.ctx is None:
            return
        url = self.ctx.net_monitor.snapshot()["share_url"]
        copy_to_clipboard(url)
        self._tray_notify("Link copied", url)
        self._notify_ui_toast("success", f"Copied: {url}")

    def show_qr_modal(self) -> None:
        self.show_dashboard()
        win = self.window
        if win is not None:
            def _open_qr() -> None:
                try:
                    win.evaluate_js("window.wtOpenQrModal && window.wtOpenQrModal()")
                except Exception:
                    pass

            threading.Timer(0.12, lambda: self._invoke_ui(_open_qr)).start()

    def toggle_pause_resume(self) -> None:
        if self.ctx is None or self.ctx.broadcaster.path is None:
            return

        async def _act() -> None:
            assert self.ctx is not None
            if self.ctx.broadcaster.paused:
                self.ctx.broadcaster.play()
            else:
                self.ctx.broadcaster.pause()
            await self.ctx.room.send_states()
            await self.ctx._push_room_and_state()

        self._run_coro(_act())

    def stop_stream_action(self) -> None:
        if self.ctx is not None:
            self._run_coro(self.ctx.stop_stream())

    def _tray_notify(self, title: str, message: str) -> None:
        if self.tray is not None:
            self.tray.notify(title, message)

    def _on_focus_ipc(self, args: list[str]) -> None:
        self.show_dashboard()
        media_args = resolve_launch_media_args(args)
        if media_args and self.ctx is not None:
            async def _open_and_play() -> None:
                assert self.ctx is not None
                await self.ctx.add_media_paths(media_args, autoplay=True)
                await self.ctx.broadcast_admin_event("focus_player", {})

            self._run_coro(_open_and_play())

    def _save_geometry_debounced(self, *_: Any) -> None:
        if getattr(self, "_is_fullscreen", False):
            return
        if self._geom_timer is not None:
            self._geom_timer.cancel()
        self._geom_timer = threading.Timer(0.6, self._persist_window_geometry)
        self._geom_timer.daemon = True
        self._geom_timer.start()

    def _persist_window_geometry(self) -> None:
        if self.window is None or getattr(self, "_is_fullscreen", False):
            return
        try:
            def _read_geom() -> tuple[int, int, int, int]:
                assert self.window is not None
                return (
                    int(self.window.width),
                    int(self.window.height),
                    int(self.window.x),
                    int(self.window.y),
                )

            w, h, x, y = self._invoke_ui(_read_geom)
            if w >= 640 and h >= 480:
                self.config.window_width = w
                self.config.window_height = h
            if -5000 < x < 10000 and -5000 < y < 10000:
                self.config.window_x = x
                self.config.window_y = y
            self.config.save(self.data_dir)
        except Exception:
            pass

    def _on_closing(self) -> Optional[bool]:
        self._persist_window_geometry()
        if not self._quitting and self.config.minimize_to_tray and self.tray is not None:
            if self.window is not None:
                self.window.hide()
            if not getattr(self, "_tray_hint_shown", False):
                self._tray_hint_shown = True
                self._tray_notify(
                    "Watch Together minimized to tray",
                    "Right-click the tray icon and choose Quit to exit.",
                )
            return False  # Cancel close -> stay alive in system tray
        return True

    def _on_session_ending(self, *_: Any) -> None:
        """Allow Windows Restart Manager / installers (and logoff) to exit cleanly instead of hiding to tray."""
        self._quitting = True
        win = self.window
        if win is not None:
            native = getattr(win, "native", None)
            if native is not None and getattr(native, "IsHandleCreated", False):
                try:
                    from System import Action  # type: ignore[import-not-found]

                    native.BeginInvoke(Action(self.quit_app))
                    return
                except Exception:
                    pass
        threading.Thread(target=self.quit_app, name="SessionEndingQuit", daemon=True).start()

    def quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        try:
            if not getattr(self, "_is_fullscreen", False):
                self._persist_window_geometry()
        except Exception:
            pass

        def _do_destroy() -> None:
            if self.window is not None:
                try:
                    self.window.destroy()
                except Exception:
                    pass

        def _stop_tray_async() -> None:
            time.sleep(0.05)
            if self.tray is not None:
                try:
                    self.tray.stop()
                except Exception:
                    pass

        threading.Thread(target=_stop_tray_async, daemon=True).start()
        try:
            self._invoke_ui(_do_destroy)
        except Exception:
            threading.Thread(target=_do_destroy, daemon=True).start()

    def _shutdown_backend(self) -> None:
        try:
            from Microsoft.Win32 import SystemEvents  # type: ignore[import-not-found]

            SystemEvents.SessionEnding -= self._on_session_ending
        except Exception:
            pass
        if self._geom_timer is not None:
            self._geom_timer.cancel()
        if self.tray is not None:
            self.tray.stop()
        if self.loop is not None and self._stop_event is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._stop_event.set)
        if self._server_thread is not None:
            self._server_thread.join(timeout=5.0)
        if self.single_instance is not None:
            self.single_instance.release()

    # ---------- Native Window Menu Actions ----------
    def _menu_open_files(self) -> None:
        paths = self.open_file_dialog()
        if paths and self.ctx is not None:
            self._run_coro(self.ctx.add_media_paths(paths, autoplay=(self.ctx.broadcaster.path is None)))

    def _menu_add_folder(self) -> None:
        folder = self.open_folder_dialog()
        if not folder or self.ctx is None:
            return
        folder_str = str(Path(folder).resolve())

        async def _scan() -> None:
            assert self.ctx is not None
            if folder_str not in self.ctx.config.library_folders:
                self.ctx.config.library_folders.append(folder_str)
                self.ctx.config.save(self.ctx.data_dir)
            await asyncio.to_thread(self.ctx.library.scan_folder, folder_str)
            await self.ctx.broadcast_admin_event(
                "library_updated",
                {
                    "folders": self.ctx.config.library_folders,
                    "library": self.ctx.library.get_library_list(),
                    "open_library": True,
                },
            )

        self._run_coro(_scan())

    # ---------- Run Main Loop ----------
    def run(self) -> None:
        try:
            self._start_backend()
        except Exception as exc:
            logger.exception("Failed starting WatchTogether backend")
            show_error_dialog(DISPLAY_NAME, f"Failed to start WatchTogether:\n{exc}")
            if self.single_instance is not None:
                self.single_instance.release()
            return

        assert self.ctx is not None
        self.ctx.on_fullscreen = self.set_fullscreen
        if getattr(sys, "frozen", False):
            try:
                ensure_open_with_registration()
            except Exception:
                pass
        if self.single_instance is not None:
            self.single_instance.start_ipc(self._on_focus_ipc)

        # Validate saved window position against current screens
        wx, wy = self.config.window_x, self.config.window_y
        try:
            screens = webview.screens
            if screens and wx is not None and wy is not None:
                inside_any = any(
                    s.x - 100 <= wx <= s.x + s.width - 100
                    and s.y - 50 <= wy <= s.y + s.height - 100
                    for s in screens
                )
                if not inside_any:
                    wx, wy = None, None
        except Exception:
            wx, wy = None, None

        webview.settings["ALLOW_DOWNLOADS"] = True
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True

        admin_url = f"http://127.0.0.1:{self.ctx.admin_port}/?token={self.ctx.admin_token}"
        bg = "#0a0a0c"

        window = webview.create_window(
            DISPLAY_NAME,
            url=admin_url,
            js_api=DesktopBridge(self),
            width=self.config.window_width,
            height=self.config.window_height,
            x=wx,
            y=wy,
            min_size=(860, 540),
            frameless=True,
            easy_drag=False,
            hidden=self.minimized,
            background_color=bg,
            text_select=True,
        )
        self.window = window
        window.events.closing += self._on_closing
        window.events.moved += self._save_geometry_debounced
        window.events.resized += self._save_geometry_debounced
        window.events.loaded += self._attach_dom_drop
        try:
            from Microsoft.Win32 import SystemEvents  # type: ignore[import-not-found]

            SystemEvents.SessionEnding += self._on_session_ending
        except Exception:
            pass

        self.tray = TrayController(
            on_open_dashboard=self.show_dashboard,
            on_copy_link=self.copy_share_link,
            on_show_qr=self.show_qr_modal,
            on_toggle_pause=self.toggle_pause_resume,
            on_stop_stream=self.stop_stream_action,
            on_open_logs=lambda: open_folder(self.data_dir / "logs"),
            on_open_data=lambda: open_folder(self.data_dir),
            on_quit=self.quit_app,
            is_paused=lambda: bool(self.ctx and self.ctx.broadcaster.paused),
            has_media=lambda: bool(self.ctx and self.ctx.broadcaster.path is not None),
        )
        self.tray.start()

        icon_path = resource_path("assets/icon.ico")
        try:
            webview.start(
                gui="edgechromium",
                private_mode=False,
                storage_path=str(self.data_dir / "webview"),
                icon=str(icon_path) if icon_path.exists() else None,
            )
        finally:
            self._shutdown_backend()
