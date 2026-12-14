"""Viewer & Admin HTTP/WebSocket servers, QR generation, and runtime application context."""

from __future__ import annotations

import asyncio
import io
import ipaddress
import json
import logging
import secrets
import socket
import time
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

import aiohttp
import psutil
import segno
from aiohttp import WSMsgType, web
from PIL import Image

from broadcaster import Broadcaster, get_gpu_status, install_gpu_h264_encoder
from downloader import DownloadJob, DownloadManager, DownloadValidationError, probe_url_formats
from config import (
    APP_NAME,
    QUALITY_PRESETS,
    AppConfig,
    EventLogStore,
    resource_path,
)
from media import (
    LibraryManager,
    MediaProbeError,
    PathValidationError,
    PlaylistItem,
    PlaylistManager,
    SubtitleCue,
    cue_at,
    extract_embedded_subtitles,
    get_or_create_thumbnail,
    load_sidecar_subtitles,
    probe_media,
    validate_media_file,
)
from netinfo import NetworkMonitor
from room import (
    Client,
    HostPermissionError,
    RoomManager,
    is_ws_origin_allowed,
    sanitize_display_text,
)
from winutils import check_firewall_status, fix_firewall_elevated, open_folder

logger = logging.getLogger(APP_NAME + ".api")
USED_COOKIE_KEY = web.RequestKey("wt_used_cookie", bool)


def render_qr_svg_bytes(url: str) -> bytes:
    """Generate a high-error-correction QR code SVG using segno."""
    qr = segno.make(url or "http://127.0.0.1:8080/", error="h")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", xmldecl=False, scale=8, border=2, dark="#111827", light="#ffffff")
    return buf.getvalue()


def render_qr_png_bytes(url: str, size: int = 1024) -> bytes:
    """Render a crisp QR code PNG using segno's matrix and Pillow."""
    qr = segno.make(url or "http://127.0.0.1:8080/", error="h")
    matrix = qr.matrix
    border = 3
    dim = len(matrix) + border * 2
    img = Image.new("RGB", (dim, dim), (255, 255, 255))
    pixels = img.load()
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val:
                pixels[c + border, r + border] = (17, 24, 39)
    scale = max(4, size // dim)
    out = img.resize((dim * scale, dim * scale), Image.Resampling.NEAREST)
    buf = io.BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def _find_suggested_port(start_port: int, bind_addr: str) -> Optional[int]:
    host = "127.0.0.1" if bind_addr in ("0.0.0.0", "", "::") else bind_addr
    for cand in range(max(1024, start_port + 1), min(65535, start_port + 50)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, cand))
            return cand
        except OSError:
            continue
        finally:
            sock.close()
    return None


class AppContext:
    """Coordinates servers, broadcaster, room, playlist, library, network monitor, and UI callbacks."""

    def __init__(
        self,
        config: AppConfig,
        data_dir: Path,
        log_store: EventLogStore,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.config = config
        self.data_dir = data_dir
        self.log_store = log_store
        self.loop = loop
        self.admin_token = secrets.token_urlsafe(32)
        self.session_token = secrets.token_urlsafe(32)
        self.csrf_token = secrets.token_urlsafe(24)

        self.library = LibraryManager(data_dir)
        self.playlist = PlaylistManager(loop_mode=config.loop_mode, shuffle=config.shuffle)
        self.broadcaster = Broadcaster(
            loop=loop,
            get_config=lambda: self.config,
            on_eof=self._handle_eof_sync,
            on_error=self._handle_worker_error_sync,
            on_fatal_error=self._handle_worker_fatal_sync,
        )
        self.room = RoomManager(
            broadcaster=self.broadcaster,
            get_config=lambda: self.config,
            on_log=self.log_store.append,
            on_viewer_join=self._handle_viewer_join,
            on_change=self._schedule_admin_push,
            on_chat=self._handle_chat_event,
        )
        self.net_monitor = NetworkMonitor(
            get_config=lambda: self.config,
            on_change=self._handle_net_change,
            interval=5.0,
        )

        # Active subtitle state
        self.active_cues: list[SubtitleCue] = []
        self.active_sub_spec: dict[str, Any] = {"source": "none"}
        self.active_audio_idx: int = 0
        self._last_sub_text: str = ""
        self._sub_task_gen: int = 0

        # Monitoring
        self.stats_history: deque[dict[str, Any]] = deque(maxlen=60)
        self.admin_ws_clients: set[web.WebSocketResponse] = set()
        self._push_pending = False

        # Servers
        self.viewer_runner: Optional[web.AppRunner] = None
        self.viewer_site: Optional[web.TCPSite] = None
        self.admin_runner: Optional[web.AppRunner] = None
        self.admin_site: Optional[web.TCPSite] = None
        self.admin_port: int = 0
        self.viewer_port_error: Optional[str] = None
        self.suggested_port: Optional[int] = None
        self.active_viewer_port: int = config.port
        self.active_bind_address: str = config.bind_address
        self.active_remote_admin: bool = config.allow_remote_admin

        # Background tasks
        self._tasks: list[asyncio.Task[None]] = []
        self._last_saved_pos_at: float = 0.0

        # Desktop hooks (set by app.py / tray.py)
        self.ui_hooks: dict[str, Callable[..., Any]] = {}
        self.on_fullscreen: Optional[Callable[[Optional[bool]], bool]] = None

        self.downloader = DownloadManager(
            loop=loop,
            on_progress=self._on_download_progress,
            on_complete=self._on_download_complete,
        )

        # Prime psutil cpu_percent baseline
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass

        self.log_store.add_listener(self._on_new_log_entry)

    # ---------- startup & shutdown ----------
    async def start(self) -> None:
        gpu_info = await asyncio.to_thread(install_gpu_h264_encoder, lambda: self.config.use_gpu)
        self.log_store.append(
            "info",
            "gpu",
            f"Encoder: {gpu_info['encoder_label']} · Decoder: {gpu_info['decoder_label']}",
        )
        self.broadcaster.start()
        self.net_monitor.start(self.loop)

        # Start Admin Server first so desktop window always opens even if viewer port conflicts
        admin_app = create_admin_app(self)
        self.admin_runner = web.AppRunner(admin_app)
        await self.admin_runner.setup()
        admin_host = "0.0.0.0" if self.config.allow_remote_admin else "127.0.0.1"
        admin_port = self.config.remote_admin_port if self.config.allow_remote_admin else 0
        self.admin_site = web.TCPSite(self.admin_runner, host=admin_host, port=admin_port)
        await self.admin_site.start()
        sockets = self.admin_site._server.sockets if self.admin_site._server else []
        self.admin_port = sockets[0].getsockname()[1] if sockets else admin_port
        self.active_remote_admin = self.config.allow_remote_admin

        # Start Viewer Server
        viewer_app = create_viewer_app(self)
        self.viewer_runner = web.AppRunner(viewer_app)
        await self.viewer_runner.setup()
        await self._bind_viewer_site(self.config.bind_address, self.config.port)

        self._tasks = [
            self.loop.create_task(self._state_loop()),
            self.loop.create_task(self._stats_loop()),
            self.loop.create_task(self._subtitle_loop()),
        ]
        # Background hygiene: prune orphaned thumbnails older than 30 days without blocking startup
        asyncio.create_task(asyncio.to_thread(self.library.prune_old_thumbs, 30))
        self.log_store.append("info", "server", f"Admin server ready on 127.0.0.1:{self.admin_port}")

    async def _bind_viewer_site(self, bind_addr: str, port: int) -> bool:
        if self.viewer_site is not None:
            try:
                await self.viewer_site.stop()
            except Exception:
                pass
            self.viewer_site = None

        try:
            assert self.viewer_runner is not None
            site = web.TCPSite(self.viewer_runner, host=bind_addr, port=port)
            await site.start()
            self.viewer_site = site
            self.viewer_port_error = None
            self.suggested_port = None
            self.active_viewer_port = port
            self.active_bind_address = bind_addr
            self.log_store.append("info", "server", f"Viewer server listening on {bind_addr}:{port}")
            return True
        except OSError as exc:
            self.viewer_port_error = f"Port {port} is already in use ({exc})."
            self.suggested_port = _find_suggested_port(port, bind_addr)
            self.log_store.append("error", "server", self.viewer_port_error)
            return False

    async def save_config_async(self) -> None:
        await asyncio.to_thread(self.config.save, self.data_dir)

    async def rebind_viewer_port(self, new_port: int, bind_addr: Optional[str] = None) -> tuple[bool, str]:
        target_port = max(1, min(int(new_port), 65535))
        target_bind = (bind_addr or self.config.bind_address).strip() or "0.0.0.0"
        ok = await self._bind_viewer_site(target_bind, target_port)
        if ok:
            self.config.port = target_port
            self.config.bind_address = target_bind
            await self.save_config_async()
            payload = await asyncio.to_thread(self.bootstrap_payload)
            await self.broadcast_admin_event("bootstrap", payload)
            return True, f"Viewer server started on {target_bind}:{target_port}"
        payload = await asyncio.to_thread(self.bootstrap_payload)
        await self.broadcast_admin_event("bootstrap", payload)
        return False, self.viewer_port_error or "Failed to bind port"

    async def stop(self) -> None:
        self._save_resume_position()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._tasks.clear()

        await self.net_monitor.stop()

        for c in list(self.room.clients.values()):
            await self.room.remove_client(c)

        for ws in list(self.admin_ws_clients):
            try:
                await ws.close()
            except Exception:
                pass
        self.admin_ws_clients.clear()

        self.broadcaster.stop()

        if self.viewer_runner is not None:
            await self.viewer_runner.cleanup()
        if self.admin_runner is not None:
            await self.admin_runner.cleanup()

    # ---------- Event hooks & loops ----------
    def _on_new_log_entry(self, entry: dict[str, Any]) -> None:
        try:
            self.loop.call_soon_threadsafe(
                lambda: self.loop.create_task(self.broadcast_admin_event("log", entry))
            )
        except RuntimeError:
            pass

    def _handle_viewer_join(self, client: Client) -> None:
        if self.config.notify_on_join:
            cb = self.ui_hooks.get("notify")
            if cb is not None:
                try:
                    cb("Viewer joined", f"{client.name} ({client.device_label}) connected")
                except Exception:
                    pass

    def _handle_net_change(self, snap: dict[str, Any]) -> None:
        self.log_store.append("info", "network", f"Active share URL: {snap['share_url']}")
        self.loop.create_task(self.broadcast_admin_event("netinfo", snap))

    def _handle_worker_error_sync(self, where: str, tb_str: str) -> None:
        short = tb_str.strip().splitlines()[-1] if tb_str.strip() else "Worker error"
        self.log_store.append("error", where, short, tb_str)
        self.loop.create_task(
            self.broadcast_admin_event("toast", {"level": "error", "message": f"{where}: {short}"})
        )

    async def _handle_chat_event(self, payload: dict[str, Any]) -> None:
        ptype = payload.get("type")
        if ptype == "chat":
            await self.broadcast_admin_event("chat", payload)
        elif ptype == "reaction":
            await self.broadcast_admin_event("reaction", payload)
        elif ptype == "chat_cleared":
            await self.broadcast_admin_event("chat_cleared", {})

    def get_download_dir(self) -> Path:
        raw = (self.config.download_dir or "").strip()
        if raw:
            p = Path(raw)
            if p.is_absolute():
                return p
        return (self.data_dir / "downloads").resolve()

    async def _on_download_progress(self, payload: dict[str, Any]) -> None:
        await self.broadcast_admin_event("download_progress", payload)

    async def _on_download_complete(self, job: DownloadJob) -> None:
        out_path = Path(job.output_path)
        folder = str(out_path.parent.resolve())
        if folder not in self.config.library_folders:
            self.config.library_folders.append(folder)
            await self.save_config_async()
        await asyncio.to_thread(self.library.scan_folder, folder)
        await self.broadcast_admin_event(
            "library_updated",
            {"folders": self.config.library_folders, "library": self.library.get_library_list()},
        )
        await self.broadcast_admin_event(
            "toast",
            {"level": "success", "message": f"Downloaded: {out_path.name}"},
        )

    def _handle_worker_fatal_sync(self, where: str, message: str) -> None:
        async def _stop_on_fatal() -> None:
            self.log_store.append("error", where, message)
            await self.stop_stream()
            await self.broadcast_admin_event(
                "toast",
                {"level": "error", "message": f"Stopped playback because the file could not be played ({message})."},
            )

        self.loop.create_task(_stop_on_fatal())

    def _handle_eof_sync(self, file_gen: int) -> None:
        self.loop.create_task(self._on_eof_async(file_gen))

    async def _on_eof_async(self, file_gen: int) -> None:
        if file_gen != self.broadcaster.file_gen or self.broadcaster.path is None:
            return
        next_item = self.playlist.next(auto=True)
        cur = self.playlist.current_item()
        if next_item is not None:
            if cur is not None and next_item.id == cur.id and self.playlist.loop_mode == "one":
                self.broadcaster.seek(0.0)
                self.broadcaster.play()
                await self.room.send_states()
            else:
                await self.play_playlist_item(next_item.id, start_pos=0.0, paused=False)
        else:
            self.broadcaster.seek(0.0)
            self.broadcaster.pause()
            await self.room.send_states()
        await self.broadcast_admin_event("playlist", self.playlist.snapshot())

    def _schedule_admin_push(self) -> None:
        if self._push_pending:
            return
        self._push_pending = True

        def _run() -> None:
            self._push_pending = False
            self.loop.create_task(self._push_room_and_state())

        try:
            self.loop.call_soon_threadsafe(_run)
        except RuntimeError:
            self._push_pending = False

    async def _push_room_and_state(self) -> None:
        await self.broadcast_admin_event(
            "state",
            {
                "playback": self.playback_snapshot(),
                "room": self.room.admin_summary(),
            },
        )

    async def _state_loop(self) -> None:
        while True:
            await asyncio.sleep(0.5)
            try:
                # Auto-start scheduled playback if countdown elapsed
                if (
                    self.room.scheduled_at is not None
                    and self.broadcaster.path is None
                    and time.time() >= self.room.scheduled_at
                ):
                    self.room.scheduled_at = None
                    if self.playlist.items:
                        target = self.playlist.current_item() or self.playlist.items[0]
                        await self.play_playlist_item(target.id)

                await self.room.send_states()
                await self._push_room_and_state()

                # Periodically persist last position for "Resume where we left off"
                now = time.monotonic()
                if self.broadcaster.path and now - self._last_saved_pos_at >= 5.0:
                    self._last_saved_pos_at = now
                    await asyncio.to_thread(self._save_resume_position)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error in state_loop")

    async def _stats_loop(self) -> None:
        proc = psutil.Process()
        while True:
            await asyncio.sleep(1.0)
            try:
                viewers = await self.room.collect_stats()
                bc_stats = self.broadcaster.get_telemetry()
                cpu_pct = round(psutil.cpu_percent(interval=None), 1)
                ram_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
                total_kbps = round(sum(v["bitrate_kbps"] for v in viewers), 1)
                sample = {
                    "ts": time.time(),
                    "cpu_pct": cpu_pct,
                    "ram_mb": ram_mb,
                    "bitrate_kbps": total_kbps,
                    "encode_fps": bc_stats["encode_fps"],
                    "frames_dropped": bc_stats["frames_dropped"],
                    "uptime_sec": bc_stats["uptime_sec"],
                    "last_error": bc_stats["last_error"],
                    "gpu": get_gpu_status(self.config.use_gpu),
                }
                self.stats_history.append(sample)
                await self.broadcast_admin_event(
                    "telemetry",
                    {
                        "current": sample,
                        "history": list(self.stats_history),
                        "viewers": viewers,
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error in stats_loop")

    async def _subtitle_loop(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            try:
                if self.broadcaster.path is None or not self.active_cues:
                    if self._last_sub_text:
                        self._last_sub_text = ""
                        await self.room.broadcast_subtitle("")
                    continue
                pos = self.broadcaster.position
                cue = cue_at(self.active_cues, pos)
                if cue != self._last_sub_text:
                    self._last_sub_text = cue
                    await self.room.broadcast_subtitle(cue)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error in subtitle_loop")

    def _save_resume_position(self) -> None:
        cur = self.playlist.current_item()
        if cur is not None and self.broadcaster.path:
            self.config.last_file = cur.path
            self.config.last_title = cur.title
            self.config.last_position = round(self.broadcaster.position, 2)
            self.config.save(self.data_dir)

    # ---------- Media & Playback Actions ----------
    async def add_media_paths(
        self,
        paths: list[str],
        *,
        play_next: bool = False,
        autoplay: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        added: list[PlaylistItem] = []
        errors: list[dict[str, str]] = []
        for raw in paths:
            try:
                info = await asyncio.to_thread(probe_media, raw)
                await asyncio.to_thread(
                    get_or_create_thumbnail,
                    info.path,
                    self.library.thumb_dir,
                    thumb_key=info.thumb_key,
                )
                self.library.record_recent(info)
                item = PlaylistItem.from_media_info(info)
                self.playlist.add(item, play_next=play_next)
                added.append(item)
                self.log_store.append("info", "media", f"Added to playlist: {info.title}")
            except (PathValidationError, MediaProbeError, Exception) as exc:
                msg = str(exc)
                errors.append({"path": str(raw), "error": msg})
                self.log_store.append("error", "media", f"Failed loading {Path(str(raw)).name}: {msg}")

        if added and autoplay:
            await self.play_playlist_item(added[0].id)

        await self.broadcast_admin_event(
            "media_updated",
            {
                "playlist": self.playlist.snapshot(),
                "recent": self.library.get_recent_list(),
            },
        )
        return [x.to_dict() for x in added], errors

    async def play_playlist_item(
        self,
        item_id: str,
        *,
        start_pos: float = 0.0,
        paused: bool = False,
        audio_idx: int = 0,
    ) -> PlaylistItem:
        item = self.playlist.play(item_id)
        if item is None:
            raise KeyError("Playlist item not found")

        validate_media_file(item.path)
        info = await asyncio.to_thread(probe_media, item.path)
        item.duration = info.duration
        item.has_video = info.has_video
        item.has_audio = info.has_audio
        item.audio_tracks = info.audio_tracks
        item.subtitle_tracks = info.subtitle_tracks
        item.sidecar_subtitles = info.sidecar_subtitles

        chosen_audio = max(0, int(audio_idx or 0))
        if info.audio_tracks and chosen_audio >= len(info.audio_tracks):
            chosen_audio = 0
        self.active_audio_idx = chosen_audio
        self.broadcaster.load_file(
            item.path,
            duration=info.duration,
            has_video=info.has_video,
            has_audio=info.has_audio,
            audio_stream_idx=chosen_audio,
            start_pos=start_pos,
            paused=paused,
        )
        self.library.record_recent(info)

        # Auto-pick first sidecar or first supported embedded subtitle track
        has_subs = bool(info.sidecar_subtitles or any(s["supported"] for s in info.subtitle_tracks))
        self.room.set_now_playing_meta(item.title, has_subs)
        self.active_cues = []
        self.active_sub_spec = {"source": "none"}
        self._last_sub_text = ""

        if info.sidecar_subtitles:
            await self.select_subtitle("sidecar", path=info.sidecar_subtitles[0]["path"])
        else:
            first_sub = next((s for s in info.subtitle_tracks if s["supported"]), None)
            if first_sub is not None:
                await self.select_subtitle("embedded", index=first_sub["index"])
            else:
                await self.room.broadcast_subtitle("")

        self.config.last_file = item.path
        self.config.last_title = item.title
        self.config.last_position = start_pos
        self.config.last_audio_idx = self.active_audio_idx
        await self.save_config_async()
        self.log_store.append("info", "playback", f"Now playing: {item.title}")

        await self.room.send_states()
        await self.broadcast_admin_event("playlist", self.playlist.snapshot())
        await self._push_room_and_state()
        return item

    async def select_subtitle(
        self,
        source: str,
        *,
        index: int = 0,
        path: Optional[str] = None,
    ) -> dict[str, Any]:
        self._sub_task_gen += 1
        my_gen = self._sub_task_gen
        self.active_cues = []
        self._last_sub_text = ""

        cur = self.playlist.current_item()
        if source == "none" or cur is None:
            self.active_sub_spec = {"source": "none"}
            await self.room.broadcast_subtitle("")
            await self._push_room_and_state()
            return self.active_sub_spec

        if source == "sidecar" and path:
            self.active_sub_spec = {"source": "sidecar", "path": path}
            cues = await asyncio.to_thread(load_sidecar_subtitles, path)
            if my_gen == self._sub_task_gen:
                self.active_cues = cues
                self.log_store.append("info", "subtitles", f"Loaded {len(cues)} sidecar subtitle cues")
        elif source == "embedded":
            self.active_sub_spec = {"source": "embedded", "index": int(index)}
            media_path = cur.path

            async def _extract_bg() -> None:
                try:
                    cues = await asyncio.to_thread(extract_embedded_subtitles, media_path, int(index))
                    if my_gen == self._sub_task_gen:
                        self.active_cues = cues
                        self.log_store.append("info", "subtitles", f"Extracted {len(cues)} embedded cues")
                        await self._push_room_and_state()
                except Exception as exc:
                    self.log_store.append("warn", "subtitles", f"Subtitle extraction error: {exc}")

            self.loop.create_task(_extract_bg())

        await self._push_room_and_state()
        return self.active_sub_spec

    async def stop_stream(self) -> None:
        await asyncio.to_thread(self._save_resume_position)
        self._sub_task_gen += 1
        self.active_cues = []
        self.active_sub_spec = {"source": "none"}
        self._last_sub_text = ""
        self.broadcaster.unload()
        self.playlist.current_id = None
        self.room.set_now_playing_meta("", False)
        self.log_store.append("info", "playback", "Stream stopped (returned to lobby)")
        await self.room.broadcast_subtitle("")
        await self.room.send_states()
        await self.broadcast_admin_event("playlist", self.playlist.snapshot())
        await self._push_room_and_state()

    def playback_snapshot(self) -> dict[str, Any]:
        cur = self.playlist.current_item()
        return {
            "mode": "playing" if self.broadcaster.path else (
                "scheduled" if self.room.scheduled_at and self.room.scheduled_at > time.time() else "lobby"
            ),
            "pos": self.broadcaster.position,
            "duration": self.broadcaster.duration,
            "paused": self.broadcaster.paused,
            "has_video": self.broadcaster.has_video,
            "has_audio": self.broadcaster.has_audio,
            "active_audio_idx": self.active_audio_idx,
            "active_subtitle": self.active_sub_spec,
            "subtitle_cues_loaded": len(self.active_cues),
            "current_item": cur.to_dict() if cur else None,
        }

    def bootstrap_payload(self) -> dict[str, Any]:
        fw = check_firewall_status(self.active_viewer_port)
        resume_offer = None
        if (
            self.config.last_file
            and self.config.last_position > 5.0
            and Path(self.config.last_file).exists()
            and self.broadcaster.path is None
        ):
            resume_offer = {
                "path": self.config.last_file,
                "title": self.config.last_title or Path(self.config.last_file).stem,
                "position": self.config.last_position,
            }
        return {
            "config": self.config.to_public_dict(),
            "csrf_token": self.csrf_token,
            "presets": QUALITY_PRESETS,
            "playback": self.playback_snapshot(),
            "playlist": self.playlist.snapshot(),
            "room": self.room.admin_summary(),
            "netinfo": self.net_monitor.snapshot(),
            "firewall": fw,
            "library": self.library.get_library_list(),
            "recent": self.library.get_recent_list(),
            "logs": self.log_store.recent(150),
            "chat_history": list(self.room.chat_history),
            "stats_history": list(self.stats_history),
            "viewer_port_error": self.viewer_port_error,
            "suggested_port": self.suggested_port,
            "active_viewer_port": self.active_viewer_port,
            "active_bind_address": self.active_bind_address,
            "active_remote_admin": self.active_remote_admin,
            "resume_offer": resume_offer,
            "first_run": not self.config.first_run_done,
            "desktop_mode": "open_file_dialog" in self.ui_hooks,
            "gpu": get_gpu_status(self.config.use_gpu),
            "download_dir": str(self.get_download_dir()),
            "downloads": self.downloader.list_jobs(),
        }

    async def broadcast_admin_event(self, event_type: str, data: Any) -> None:
        if not self.admin_ws_clients:
            return
        msg = json.dumps({"type": event_type, "data": data})
        for ws in list(self.admin_ws_clients):
            try:
                await ws.send_str(msg)
            except Exception:
                self.admin_ws_clients.discard(ws)


# ---------------- Shared WebRTC Signaling Loop ----------------

async def validate_remote_stream_target(
    raw_target: str,
    *,
    blocked_local_port: int = 0,
) -> tuple[str, str, str]:
    """
    Validate and normalize a remote WatchTogether server URL/host for WebSocket relay.
    Returns (upstream_ws_base_url, origin_url, display_url) and blocks SSRF/metadata targets.
    """
    raw = (raw_target or "").strip()
    if not raw or len(raw) > 300:
        raise ValueError("Enter a valid stream link or host:port.")
    has_scheme = "://" in raw
    normalized = raw if has_scheme else f"http://{raw}"
    try:
        parsed = urllib.parse.urlparse(normalized)
    except Exception as exc:
        raise ValueError("Invalid stream URL.") from exc

    if parsed.scheme.lower() not in ("http", "https", "ws", "wss"):
        raise ValueError("Only http/https/ws/wss WatchTogether links are supported.")
    if parsed.username or parsed.password:
        raise ValueError("Stream links must not contain embedded credentials.")
    if parsed.fragment:
        raise ValueError("Invalid stream link fragment.")
    hostname = (parsed.hostname or "").strip()
    if not hostname:
        raise ValueError("Missing host address in stream link.")

    path = (parsed.path or "").strip()
    if path not in ("", "/", "/ws"):
        raise ValueError("Stream link path must point to a WatchTogether root or /ws endpoint.")

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid port number in stream link.") from exc

    if explicit_port is not None:
        port = explicit_port
    elif not has_scheme:
        port = 8080
    elif parsed.scheme.lower() in ("https", "wss"):
        port = 443
    else:
        port = 80
    if not (1 <= port <= 65535):
        raise ValueError("Port must be between 1 and 65535.")

    low_host = hostname.lower()
    if low_host in ("metadata.google.internal",) or low_host.endswith(".internal"):
        raise ValueError("Access to internal metadata hosts is blocked.")

    if blocked_local_port and port == blocked_local_port and low_host in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Cannot connect to the local admin port as a video stream.")

    # Resolve hostname and reject unspecified, multicast, or link-local/metadata IPs (169.254.x.x, fe80::)
    async def _check_ip(ip_str: str) -> None:
        ip_obj = ipaddress.ip_address(ip_str.split("%", 1)[0])
        if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_link_local:
            raise ValueError(f"Blocked unsafe IP address: {ip_obj}")

    try:
        ipaddress.ip_address(hostname.split("%", 1)[0])
        await _check_ip(hostname)
    except ValueError as exc:
        if "Blocked unsafe" in str(exc):
            raise
        try:
            infos = await asyncio.to_thread(
                socket.getaddrinfo, hostname, port, 0, socket.SOCK_STREAM
            )
        except OSError as dns_exc:
            raise ValueError(f"Could not resolve host '{hostname}': {dns_exc}") from dns_exc
        if not infos:
            raise ValueError(f"Host '{hostname}' did not resolve to any address.")
        for _, _, _, _, sockaddr in infos:
            await _check_ip(str(sockaddr[0]))

    ws_scheme = "wss" if parsed.scheme.lower() in ("https", "wss") else "ws"
    http_scheme = "https" if ws_scheme == "wss" else "http"
    host_hdr = f"[{hostname}]:{port}" if ":" in hostname else f"{hostname}:{port}"
    return f"{ws_scheme}://{host_hdr}/ws", f"{http_scheme}://{host_hdr}", f"{http_scheme}://{host_hdr}/"


async def _handle_webrtc_ws(
    ctx: AppContext,
    request: web.Request,
    *,
    is_admin_preview: bool,
) -> web.WebSocketResponse:
    if not is_ws_origin_allowed(
        request.headers.get("Origin"),
        request.host,
        require_origin=is_admin_preview and bool(request.get(USED_COOKIE_KEY, False)),
    ):
        return web.Response(status=403, text="Invalid Origin")

    peer_ip = request.remote or "127.0.0.1"
    ua = request.headers.get("User-Agent", "")
    initial_name = sanitize_display_text(request.query.get("name", ""), 32)
    pin_param = request.query.get("pin", "")

    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)

    if not is_admin_preview:
        gate = ctx.room.check_join_allowed(peer_ip)
        if gate is not None:
            code, msg = gate
            await ws.send_json({"type": "error", "code": code, "message": msg})
            await ws.close(code=4003, message=msg.encode("utf-8"))
            return ws

    authorized = is_admin_preview or not ctx.room.pin_enabled
    if not authorized and pin_param:
        ok, err_msg = ctx.room.verify_pin(peer_ip, pin_param)
        if ok:
            authorized = True
        else:
            await ws.send_json({"type": "auth_required", "pin_required": True, "error": err_msg})

    if not authorized and not pin_param:
        await ws.send_json({"type": "auth_required", "pin_required": True, "error": ""})

    client: Optional[Client] = None

    def _ensure_joined(name_override: str = "") -> Client:
        nonlocal client
        if client is None:
            client = Client(
                ws,
                ip=peer_ip,
                user_agent=ua,
                name=name_override or initial_name,
                is_admin_preview=is_admin_preview,
            )
            ctx.room.add_client(client)
        return client

    if authorized:
        c = _ensure_joined()
        await ws.send_json(ctx.room.build_state_payload(c))
        if ctx.room._current_subtitle:
            await ws.send_json({"type": "subtitle", "text": ctx.room._current_subtitle})
        if ctx.room.chat_enabled and ctx.room.chat_history:
            for item in ctx.room.chat_history:
                await ws.send_json(item)

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue

            mtype = data.get("type")
            if mtype == "auth":
                if authorized:
                    continue
                ok, err_msg = ctx.room.verify_pin(peer_ip, str(data.get("pin", "")))
                if not ok:
                    await ws.send_json({"type": "auth_required", "pin_required": True, "error": err_msg})
                    continue
                gate = ctx.room.check_join_allowed(peer_ip)
                if gate is not None:
                    await ws.send_json({"type": "error", "code": gate[0], "message": gate[1]})
                    await ws.close()
                    break
                authorized = True
                c = _ensure_joined(str(data.get("name", "")))
                await ws.send_json(ctx.room.build_state_payload(c))
                continue

            if not authorized:
                await ws.send_json({"type": "auth_required", "pin_required": True, "error": "PIN required"})
                continue

            assert client is not None
            if mtype == "offer":
                await ctx.room.handle_offer(client, data)
            elif mtype == "control":
                if ctx.room.handle_viewer_control(client, data):
                    await ctx.room.send_states()
                    await ctx._push_room_and_state()
            elif mtype == "set_name" and not is_admin_preview:
                new_name = sanitize_display_text(str(data.get("name", "")), 32)
                if new_name:
                    ctx.room.rename_client(client.id, new_name)
                    await ctx.room.send_states()
            elif mtype == "chat":
                if not ctx.room.chat_enabled:
                    await ws.send_json({"type": "chat_error", "message": "Room chat is turned off by the host."})
                elif client.muted_chat:
                    await ws.send_json({"type": "chat_error", "message": "Your chat was muted by the host."})
                else:
                    text = sanitize_display_text(str(data.get("text", "")), 240)
                    if text:
                        await ctx.room.broadcast_chat_or_reaction({
                            "type": "chat",
                            "id": secrets.token_hex(4),
                            "name": client.name,
                            "is_host": bool(client.id == ctx.room.host_id),
                            "text": text,
                            "ts": time.time(),
                        })
            elif mtype == "reaction":
                if not ctx.room.chat_enabled or client.muted_chat:
                    continue
                emoji = sanitize_display_text(str(data.get("emoji", "")), 8)
                if emoji:
                    await ctx.room.broadcast_chat_or_reaction({
                        "type": "reaction",
                        "name": client.name,
                        "emoji": emoji,
                    })
    finally:
        if client is not None:
            await ctx.room.remove_client(client)

    return ws


# ---------------- Viewer HTTP App (0.0.0.0:PORT) ----------------

def _serve_static_file(base_dir: Path, rel_name: str, content_type_map: dict[str, str]) -> web.Response:
    if not rel_name or "/" in rel_name or "\\" in rel_name or ".." in rel_name:
        raise web.HTTPNotFound()
    target = (base_dir / rel_name).resolve()
    if not target.is_relative_to(base_dir.resolve()) or not target.is_file():
        raise web.HTTPNotFound()
    ctype = content_type_map.get(target.suffix.lower(), "application/octet-stream")
    return web.Response(
        body=target.read_bytes(),
        content_type=ctype,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def create_viewer_app(ctx: AppContext) -> web.Application:
    """Create the isolated viewer application (ONLY viewer page, viewer assets, and /ws)."""
    viewer_dir = resource_path("static/viewer")
    ctypes = {
        ".html": "text/html",
        ".css": "text/css",
        ".js": "application/javascript",
        ".png": "image/png",
        ".svg": "image/svg+xml",
    }

    app = web.Application()

    async def viewer_index(request: web.Request) -> web.Response:
        return _serve_static_file(viewer_dir, "index.html", ctypes)

    async def viewer_asset(request: web.Request) -> web.Response:
        return _serve_static_file(viewer_dir, request.match_info["filename"], ctypes)

    async def viewer_ws(request: web.Request) -> web.WebSocketResponse:
        return await _handle_webrtc_ws(ctx, request, is_admin_preview=False)

    async def favicon(request: web.Request) -> web.Response:
        ico = resource_path("assets/icon.ico")
        if not ico.is_file():
            raise web.HTTPNotFound()
        return web.Response(body=ico.read_bytes(), content_type="image/x-icon")

    app.router.add_get("/", viewer_index)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_get("/static/viewer/{filename}", viewer_asset)
    app.router.add_get("/ws", viewer_ws)
    return app


# ---------------- Admin HTTP App (127.0.0.1:<admin_port>) ----------------

def create_admin_app(ctx: AppContext) -> web.Application:
    """Create the token-protected Admin API & UI server."""
    admin_dir = resource_path("static/admin")
    ctypes = {
        ".html": "text/html",
        ".css": "text/css",
        ".js": "application/javascript",
        ".svg": "image/svg+xml",
        ".png": "image/png",
        ".ico": "image/x-icon",
    }

    def _authenticate(request: web.Request) -> tuple[bool, bool]:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            if secrets.compare_digest(auth[7:].strip(), ctx.admin_token):
                return True, False
        hdr = request.headers.get("X-Admin-Token", "").strip()
        if hdr and secrets.compare_digest(hdr, ctx.admin_token):
            return True, False
        sess = request.cookies.get("wt_session", "").strip()
        if sess and secrets.compare_digest(sess, ctx.session_token):
            return True, True
        return False, False

    @web.middleware
    async def auth_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        if request.path == "/favicon.ico":
            return await handler(request)

        # Launch/bootstrap URL exchange: convert ?token= once into HttpOnly SameSite=Strict session cookie and redirect to /
        q_token = request.query.get("token", "").strip()
        if request.method == "GET" and request.path == "/" and q_token:
            if not secrets.compare_digest(q_token, ctx.admin_token):
                return web.json_response({"error": "Unauthorized"}, status=401)
            redirect_resp = web.Response(
                status=302,
                headers={
                    "Location": "/",
                    "Cache-Control": "no-store",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                },
            )
            redirect_resp.set_cookie(
                "wt_session",
                ctx.session_token,
                httponly=True,
                samesite="Strict",
                path="/",
            )
            return redirect_resp

        authed, used_cookie = _authenticate(request)
        if not authed:
            return web.json_response({"error": "Unauthorized"}, status=401)

        if used_cookie and request.method not in ("GET", "HEAD", "OPTIONS"):
            csrf_hdr = request.headers.get("X-CSRF-Token", "").strip()
            if not secrets.compare_digest(csrf_hdr, ctx.csrf_token):
                return web.json_response({"error": "CSRF token missing or invalid"}, status=403)

        request[USED_COOKIE_KEY] = used_cookie
        resp = await handler(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    app = web.Application(middlewares=[auth_middleware], client_max_size=2 * 1024 * 1024)

    async def admin_index(request: web.Request) -> web.Response:
        return _serve_static_file(admin_dir, "index.html", ctypes)

    async def admin_asset(request: web.Request) -> web.Response:
        return _serve_static_file(admin_dir, request.match_info["filename"], ctypes)

    async def admin_ws(request: web.Request) -> web.WebSocketResponse:
        if not is_ws_origin_allowed(
            request.headers.get("Origin"),
            request.host,
            require_origin=bool(request.get(USED_COOKIE_KEY, False)),
        ):
            return web.Response(status=403, text="Invalid Origin")
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        ctx.admin_ws_clients.add(ws)
        payload = await asyncio.to_thread(ctx.bootstrap_payload)
        await ws.send_json({"type": "bootstrap", "data": payload})
        try:
            async for _ in ws:
                pass
        finally:
            ctx.admin_ws_clients.discard(ws)
        return ws

    async def admin_preview_ws(request: web.Request) -> web.WebSocketResponse:
        return await _handle_webrtc_ws(ctx, request, is_admin_preview=True)

    async def admin_remote_ws(request: web.Request) -> web.WebSocketResponse:
        if not is_ws_origin_allowed(
            request.headers.get("Origin"),
            request.host,
            require_origin=bool(request.get(USED_COOKIE_KEY, False)),
        ):
            return web.Response(status=403, text="Invalid Origin")

        target_raw = request.query.get("target", "")
        name = sanitize_display_text(request.query.get("name", ""), 32)
        pin = str(request.query.get("pin", "") or "")[:16]

        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1024 * 1024)
        await ws.prepare(request)

        try:
            ws_base, origin_url, display_url = await validate_remote_stream_target(
                target_raw,
                blocked_local_port=ctx.admin_port,
            )
        except ValueError as exc:
            await ws.send_json({"type": "error", "code": "invalid_target", "message": str(exc)})
            await ws.close()
            return ws

        qs: dict[str, str] = {}
        if name:
            qs["name"] = name
        if pin:
            qs["pin"] = pin
        upstream_url = ws_base + (f"?{urllib.parse.urlencode(qs)}" if qs else "")

        timeout = aiohttp.ClientTimeout(total=None, connect=8.0, sock_connect=8.0)
        recorded = False
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.ws_connect(
                    upstream_url,
                    headers={
                        "Origin": origin_url,
                        "User-Agent": "WatchTogether-Desktop/2.0 (Windows NT)",
                    },
                    heartbeat=20.0,
                    max_msg_size=1024 * 1024,
                ) as upstream:
                    async def _up_to_down() -> None:
                        nonlocal recorded
                        async for msg in upstream:
                            if msg.type == WSMsgType.TEXT:
                                if not recorded:
                                    try:
                                        parsed_msg = json.loads(msg.data)
                                        if parsed_msg.get("type") in ("hello", "state", "answer"):
                                            recorded = True
                                            host_label = urllib.parse.urlparse(display_url).netloc or display_url
                                            entries = [
                                                r for r in ctx.config.recent_streams
                                                if r.get("url") != display_url
                                            ]
                                            entries.insert(
                                                0,
                                                {
                                                    "url": display_url,
                                                    "label": host_label,
                                                    "nickname": name,
                                                    "last_joined": time.time(),
                                                },
                                            )
                                            ctx.config.recent_streams = entries[:15]
                                            await ctx.save_config_async()
                                            await ctx.broadcast_admin_event(
                                                "remote_streams", ctx.config.recent_streams
                                            )
                                    except Exception:
                                        pass
                                await ws.send_str(msg.data)
                            elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                                break

                    async def _down_to_up() -> None:
                        async for msg in ws:
                            if msg.type == WSMsgType.TEXT:
                                await upstream.send_str(msg.data)
                            elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                                break

                    t1 = asyncio.create_task(_up_to_down())
                    t2 = asyncio.create_task(_down_to_up())
                    done, pending = await asyncio.wait(
                        [t1, t2], return_when=asyncio.FIRST_COMPLETED
                    )
                    for p in pending:
                        p.cancel()
                    for d in done:
                        if not d.cancelled():
                            d.exception()
        except Exception as exc:
            logger.info("Remote stream relay failed (%s): %s", display_url, exc)
            if not ws.closed:
                await ws.send_json({
                    "type": "error",
                    "code": "connect_failed",
                    "message": f"Could not reach stream at {display_url} ({exc}). Check the IP, port, and Windows Firewall.",
                })
        if not ws.closed:
            await ws.close()
        return ws

    # ---- REST endpoints ----
    async def get_bootstrap(request: web.Request) -> web.Response:
        payload = await asyncio.to_thread(ctx.bootstrap_payload)
        return web.json_response(payload)

    async def dialog_open(request: web.Request) -> web.Response:
        cb = ctx.ui_hooks.get("open_file_dialog")
        if cb is None:
            return web.json_response({"error": "Native file dialog unavailable in headless mode"}, status=400)
        body = await _read_json(request)
        paths = await asyncio.to_thread(cb)
        if not paths:
            return web.json_response({"added": [], "errors": [], "cancelled": True})
        autoplay = bool(body.get("autoplay", ctx.broadcaster.path is None))
        added, errors = await ctx.add_media_paths(list(paths), autoplay=autoplay)
        return web.json_response({"added": added, "errors": errors, "cancelled": False})

    async def dialog_folder(request: web.Request) -> web.Response:
        cb = ctx.ui_hooks.get("open_folder_dialog")
        if cb is None:
            return web.json_response({"error": "Native folder dialog unavailable in headless mode"}, status=400)
        folder = await asyncio.to_thread(cb)
        if not folder:
            return web.json_response({"cancelled": True})
        folder_str = str(Path(folder).resolve())
        if folder_str not in ctx.config.library_folders:
            ctx.config.library_folders.append(folder_str)
            await ctx.save_config_async()
        items = await asyncio.to_thread(ctx.library.scan_folder, folder_str)
        await ctx.broadcast_admin_event(
            "library_updated",
            {
                "folders": ctx.config.library_folders,
                "library": ctx.library.get_library_list(),
                "open_library": True,
            },
        )
        return web.json_response({"cancelled": False, "folder": folder_str, "count": len(items)})

    async def files_add(request: web.Request) -> web.Response:
        body = await _read_json(request)
        paths = body.get("paths") or []
        if isinstance(paths, str):
            paths = [paths]
        autoplay = bool(body.get("autoplay", ctx.broadcaster.path is None))
        play_next = bool(body.get("play_next", False))
        added, errors = await ctx.add_media_paths(
            [str(p) for p in paths], play_next=play_next, autoplay=autoplay
        )
        status = 400 if (errors and not added) else 200
        return web.json_response({"added": added, "errors": errors}, status=status)

    async def files_probe(request: web.Request) -> web.Response:
        body = await _read_json(request)
        raw_path = str(body.get("path", ""))
        try:
            info = await asyncio.to_thread(probe_media, raw_path)
            return web.json_response(info.to_dict())
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def get_thumb(request: web.Request) -> web.Response:
        key = request.query.get("key", "")
        p = ctx.library.find_thumb_by_key(key)
        if p is None:
            raise web.HTTPNotFound()
        return web.Response(body=p.read_bytes(), content_type="image/jpeg")

    async def get_library(request: web.Request) -> web.Response:
        return web.json_response({
            "folders": ctx.config.library_folders,
            "library": ctx.library.get_library_list(),
        })

    async def library_scan(request: web.Request) -> web.Response:
        body = await _read_json(request)
        folder = body.get("folder")
        if folder:
            try:
                resolved = str(Path(str(folder)).resolve(strict=True))
            except OSError:
                return web.json_response({"error": "Folder does not exist"}, status=400)
            if resolved not in ctx.config.library_folders:
                ctx.config.library_folders.append(resolved)
                await ctx.save_config_async()
            targets = [resolved]
        else:
            targets = list(ctx.config.library_folders)

        total = 0
        for f in targets:
            try:
                res = await asyncio.to_thread(ctx.library.scan_folder, f)
                total += len(res)
            except Exception as exc:
                ctx.log_store.append("warn", "library", f"Scan skipped {f}: {exc}")

        await ctx.broadcast_admin_event(
            "library_updated",
            {
                "folders": ctx.config.library_folders,
                "library": ctx.library.get_library_list(),
                "open_library": True,
            },
        )
        return web.json_response({"scanned": total, "library": ctx.library.get_library_list()})

    async def library_remove_root(request: web.Request) -> web.Response:
        body = await _read_json(request)
        folder = str(body.get("folder", ""))
        ctx.config.library_folders = [
            f for f in ctx.config.library_folders if f.lower() != folder.lower()
        ]
        await ctx.save_config_async()
        ctx.library.remove_folder(folder)
        await ctx.broadcast_admin_event(
            "library_updated",
            {"folders": ctx.config.library_folders, "library": ctx.library.get_library_list()},
        )
        return web.json_response({"folders": ctx.config.library_folders})

    # ---- Playlist ----
    async def playlist_play(request: web.Request) -> web.Response:
        body = await _read_json(request)
        item_id = str(body.get("id", ""))
        try:
            item = await ctx.play_playlist_item(item_id)
            return web.json_response({"playing": item.to_dict()})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def playlist_remove(request: web.Request) -> web.Response:
        body = await _read_json(request)
        item_id = str(body.get("id", ""))
        old_idx = next((i for i, x in enumerate(ctx.playlist.items) if x.id == item_id), -1)
        removed, was_current = ctx.playlist.remove(item_id)
        if removed is None:
            return web.json_response({"error": "Not found"}, status=404)
        if was_current:
            nxt = (
                ctx.playlist.items[min(old_idx, len(ctx.playlist.items) - 1)]
                if ctx.playlist.items and old_idx >= 0
                else None
            )
            if nxt is not None:
                await ctx.play_playlist_item(nxt.id)
            else:
                await ctx.stop_stream()
        await ctx.broadcast_admin_event("playlist", ctx.playlist.snapshot())
        return web.json_response({"playlist": ctx.playlist.snapshot()})

    async def playlist_reorder(request: web.Request) -> web.Response:
        body = await _read_json(request)
        ordered = [str(x) for x in (body.get("ids") or [])]
        ctx.playlist.reorder(ordered)
        await ctx.broadcast_admin_event("playlist", ctx.playlist.snapshot())
        return web.json_response({"playlist": ctx.playlist.snapshot()})

    async def playlist_mode(request: web.Request) -> web.Response:
        body = await _read_json(request)
        if "loop_mode" in body:
            try:
                ctx.config.loop_mode = ctx.playlist.set_loop_mode(str(body["loop_mode"]))
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
        if "shuffle" in body:
            ctx.config.shuffle = ctx.playlist.set_shuffle(bool(body["shuffle"]))
        await ctx.save_config_async()
        await ctx.broadcast_admin_event("playlist", ctx.playlist.snapshot())
        return web.json_response({"playlist": ctx.playlist.snapshot()})

    async def playlist_clear(request: web.Request) -> web.Response:
        ctx.playlist.clear()
        await ctx.stop_stream()
        return web.json_response({"playlist": ctx.playlist.snapshot()})

    # ---- Playback & Track Controls ----
    async def control_playback(request: web.Request) -> web.Response:
        body = await _read_json(request)
        action = str(body.get("action", ""))
        if action == "play":
            if ctx.broadcaster.path is None and ctx.playlist.items:
                target = ctx.playlist.current_item() or ctx.playlist.items[0]
                await ctx.play_playlist_item(target.id)
            else:
                ctx.broadcaster.play()
        elif action == "pause":
            ctx.broadcaster.pause()
        elif action == "toggle":
            if ctx.broadcaster.paused:
                ctx.broadcaster.play()
            else:
                ctx.broadcaster.pause()
        elif action == "seek":
            ctx.broadcaster.seek(float(body.get("t", 0.0)))
        elif action == "next":
            nxt = ctx.playlist.next(auto=False)
            if nxt is not None:
                await ctx.play_playlist_item(nxt.id)
        elif action == "prev":
            prv = ctx.playlist.prev()
            if prv is not None:
                await ctx.play_playlist_item(prv.id)
        elif action == "stop":
            await ctx.stop_stream()
        elif action == "resume_last":
            last_path = ctx.config.last_file
            last_pos = float(ctx.config.last_position or 0.0)
            if not last_path or not Path(last_path).exists():
                return web.json_response({"error": "Last file is unavailable"}, status=404)
            existing = next((x for x in ctx.playlist.items if x.path == last_path), None)
            if existing is None:
                added, errs = await ctx.add_media_paths([last_path], autoplay=False)
                if not added:
                    return web.json_response({"error": errs[0]["error"]}, status=400)
                target_id = added[0]["id"]
            else:
                target_id = existing.id
            await ctx.play_playlist_item(
                target_id,
                start_pos=last_pos,
                paused=False,
                audio_idx=int(ctx.config.last_audio_idx or 0),
            )
        else:
            return web.json_response({"error": f"Unknown action: {action}"}, status=400)

        await ctx.room.send_states()
        await ctx._push_room_and_state()
        return web.json_response({"playback": ctx.playback_snapshot()})

    async def set_audio_track(request: web.Request) -> web.Response:
        body = await _read_json(request)
        idx = max(0, int(body.get("index", 0)))
        ctx.active_audio_idx = idx
        ctx.config.last_audio_idx = idx
        await ctx.save_config_async()
        ctx.broadcaster.set_audio_stream(idx)
        ctx.log_store.append("info", "audio", f"Switched to audio track #{idx + 1}")
        await ctx._push_room_and_state()
        return web.json_response({"playback": ctx.playback_snapshot()})

    async def set_subtitle_track(request: web.Request) -> web.Response:
        body = await _read_json(request)
        source = str(body.get("source", "none"))
        idx = int(body.get("index", 0))
        path = body.get("path")
        spec = await ctx.select_subtitle(source, index=idx, path=str(path) if path else None)
        return web.json_response({"active_subtitle": spec})

    # ---- Host & Clients & Room ----
    async def host_control(request: web.Request) -> web.Response:
        body = await _read_json(request)
        try:
            if "policy" in body:
                p = ctx.room.set_host_policy(str(body["policy"]))
                ctx.config.host_policy = p
            if body.get("take"):
                ctx.room.take_host()
            if body.get("release"):
                ctx.room.release_host()
            if "assign_id" in body and body["assign_id"]:
                ctx.room.assign_host(str(body["assign_id"]))
            if "let_everyone_control" in body:
                ctx.room.let_everyone_control = bool(body["let_everyone_control"])
                ctx.config.let_everyone_control = ctx.room.let_everyone_control
            if "pause_on_host_disconnect" in body:
                ctx.room.pause_on_host_disconnect = bool(body["pause_on_host_disconnect"])
                ctx.config.pause_on_host_disconnect = ctx.room.pause_on_host_disconnect
            await ctx.save_config_async()
            await ctx.room.send_states()
            await ctx._push_room_and_state()
            return web.json_response({"room": ctx.room.admin_summary()})
        except HostPermissionError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except (KeyError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def client_action(request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        action = request.match_info["action"]
        body = await _read_json(request)
        if action == "kick":
            ok = await ctx.room.kick_client(cid)
            return web.json_response({"ok": ok}, status=200 if ok else 404)
        if action == "ban":
            ip = await ctx.room.ban_client(cid)
            return web.json_response({"ok": bool(ip), "ip": ip}, status=200 if ip else 404)
        if action == "rename":
            name = ctx.room.rename_client(cid, str(body.get("name", "")))
            if not name:
                return web.json_response({"error": "Invalid name or client"}, status=400)
            await ctx.room.send_states()
            return web.json_response({"name": name})
        if action == "mute":
            muted = ctx.room.toggle_mute_chat(cid)
            if muted is None:
                return web.json_response({"error": "Client not found"}, status=404)
            await ctx.room.send_states()
            return web.json_response({"muted_chat": muted})
        raise web.HTTPNotFound()

    async def room_settings(request: web.Request) -> web.Response:
        body = await _read_json(request)
        if "locked" in body:
            ctx.room.locked = bool(body["locked"])
        if "max_viewers" in body:
            ctx.room.max_viewers = max(1, min(int(body["max_viewers"]), 50))
            ctx.config.max_viewers = ctx.room.max_viewers
        if "pin_enabled" in body:
            ctx.room.pin_enabled = bool(body["pin_enabled"])
            ctx.config.pin_enabled = ctx.room.pin_enabled
        if "pin_code" in body:
            code = str(body["pin_code"] or "").strip()[:16]
            if code:
                ctx.room.pin_code = code
                ctx.config.pin_code = code
        if "include_pin_in_link" in body:
            ctx.room.include_pin_in_link = bool(body["include_pin_in_link"])
            ctx.config.include_pin_in_link = ctx.room.include_pin_in_link
        if "chat_enabled" in body:
            ctx.room.chat_enabled = bool(body["chat_enabled"])
            ctx.config.chat_enabled = ctx.room.chat_enabled
        if "scheduled_at" in body:
            val = body["scheduled_at"]
            ctx.room.scheduled_at = float(val) if val else None
        if body.get("unban_ip"):
            ctx.room.banned_ips.discard(str(body["unban_ip"]))
        if body.get("kick_all"):
            await ctx.room.kick_all()

        await ctx.save_config_async()
        await ctx.room.send_states()
        await ctx._push_room_and_state()
        net_snap = ctx.net_monitor.snapshot()
        await ctx.broadcast_admin_event("netinfo", net_snap)
        return web.json_response({"room": ctx.room.admin_summary(), "netinfo": net_snap})

    # ---- Network, QR, Config, Firewall ----
    async def get_netinfo(request: web.Request) -> web.Response:
        return web.json_response(ctx.net_monitor.snapshot())

    async def put_netinfo(request: web.Request) -> web.Response:
        body = await _read_json(request)
        if "selected_ip" in body:
            ctx.config.selected_ip = str(body["selected_ip"] or "").strip()
        if "manual_host" in body:
            ctx.config.manual_host = str(body["manual_host"] or "").strip()
        await ctx.save_config_async()
        snap = ctx.net_monitor.snapshot()
        await ctx.broadcast_admin_event("netinfo", snap)
        return web.json_response(snap)

    async def get_qr_svg(request: web.Request) -> web.Response:
        url = request.query.get("url") or ctx.net_monitor.snapshot()["share_url"]
        svg = render_qr_svg_bytes(url)
        return web.Response(body=svg, content_type="image/svg+xml")

    async def get_qr_png(request: web.Request) -> web.Response:
        url = request.query.get("url") or ctx.net_monitor.snapshot()["share_url"]
        png = render_qr_png_bytes(url)
        return web.Response(body=png, content_type="image/png")

    async def save_qr_dialog(request: web.Request) -> web.Response:
        body = await _read_json(request)
        fmt = "png" if str(body.get("format", "svg")).lower() == "png" else "svg"
        url = str(body.get("url") or ctx.net_monitor.snapshot()["share_url"])
        cb = ctx.ui_hooks.get("save_qr_dialog")
        if cb is None:
            return web.json_response({"error": "Native save dialog unavailable"}, status=400)
        data = render_qr_png_bytes(url) if fmt == "png" else render_qr_svg_bytes(url)
        saved_path = await asyncio.to_thread(cb, fmt, data)
        return web.json_response({"saved": saved_path, "cancelled": not bool(saved_path)})

    async def get_config(request: web.Request) -> web.Response:
        return web.json_response({"config": ctx.config.to_public_dict(), "presets": QUALITY_PRESETS})

    async def put_config(request: web.Request) -> web.Response:
        body = await _read_json(request)
        preset = body.get("preset")
        if preset in QUALITY_PRESETS:
            for k, v in QUALITY_PRESETS[preset].items():
                setattr(ctx.config, k, v)

        editable = {
            "max_width",
            "max_height",
            "max_fps",
            "use_h264",
            "use_gpu",
            "late_drop",
            "bitrate_cap",
            "target_bitrate",
            "port",
            "bind_address",
            "allow_remote_admin",
            "minimize_to_tray",
            "notify_on_join",
            "start_with_windows",
            "reset_when_guests_leave",
            "theme",
            "first_run_done",
        }
        for key in editable:
            if key in body:
                setattr(ctx.config, key, body[key])

        ctx.config.clamp_and_normalize()
        await ctx.save_config_async()
        ctx.room.update_live_encoders_bitrate(ctx.config.target_bitrate, ctx.config.bitrate_cap)

        if "start_with_windows" in body:
            cb = ctx.ui_hooks.get("set_autostart")
            if cb is not None:
                await asyncio.to_thread(cb, ctx.config.start_with_windows)

        if body.get("rebind_now") and (
            ctx.config.port != ctx.active_viewer_port
            or ctx.config.bind_address != ctx.active_bind_address
            or ctx.viewer_port_error
        ):
            ok, msg = await ctx.rebind_viewer_port(ctx.config.port, ctx.config.bind_address)
            if not ok:
                return web.json_response({"error": msg, "config": ctx.config.to_public_dict()}, status=409)

        restart_required = (
            ctx.config.port != ctx.active_viewer_port
            or ctx.config.bind_address != ctx.active_bind_address
            or ctx.config.allow_remote_admin != ctx.active_remote_admin
        )
        snap = ctx.net_monitor.snapshot()
        await ctx.broadcast_admin_event(
            "config_updated",
            {
                "config": ctx.config.to_public_dict(),
                "restart_required": restart_required,
                "gpu": get_gpu_status(ctx.config.use_gpu),
            },
        )
        await ctx.broadcast_admin_event("netinfo", snap)
        return web.json_response({
            "config": ctx.config.to_public_dict(),
            "restart_required": restart_required,
        })

    async def fix_firewall(request: web.Request) -> web.Response:
        ok, msg = await asyncio.to_thread(fix_firewall_elevated, ctx.active_viewer_port)
        fw = await asyncio.to_thread(check_firewall_status, ctx.active_viewer_port)
        await ctx.broadcast_admin_event("firewall", fw)
        if ok:
            ctx.log_store.append("info", "firewall", msg)
            return web.json_response({"ok": True, "message": msg, "firewall": fw})
        ctx.log_store.append("warn", "firewall", msg)
        return web.json_response({"ok": False, "message": msg, "firewall": fw}, status=400)

    async def system_action(request: web.Request) -> web.Response:
        body = await _read_json(request)
        act = str(body.get("action", ""))
        if act == "open_logs":
            open_folder(ctx.data_dir / "logs")
        elif act == "open_data":
            open_folder(ctx.data_dir)
        elif act == "open_browser":
            import webbrowser
            url = ctx.net_monitor.snapshot()["share_url"]
            webbrowser.open(url)
        elif act == "dismiss_welcome":
            ctx.config.first_run_done = True
            await ctx.save_config_async()
        else:
            return web.json_response({"error": f"Unknown action: {act}"}, status=400)
        return web.json_response({"ok": True})

    async def get_remote_streams(request: web.Request) -> web.Response:
        return web.json_response({"recent_streams": ctx.config.recent_streams})

    async def post_remote_streams(request: web.Request) -> web.Response:
        body = await _read_json(request)
        act = str(body.get("action", "remove"))
        target_url = str(body.get("url", "")).strip()
        if act == "clear":
            ctx.config.recent_streams = []
        elif target_url:
            ctx.config.recent_streams = [
                r for r in ctx.config.recent_streams if r.get("url") != target_url
            ]
        await ctx.save_config_async()
        await ctx.broadcast_admin_event("remote_streams", ctx.config.recent_streams)
        return web.json_response({"recent_streams": ctx.config.recent_streams})

    async def admin_chat_action(request: web.Request) -> web.Response:
        body = await _read_json(request)
        action = str(body.get("action", "chat")).lower()
        if action == "clear":
            await ctx.room.clear_chat()
            return web.json_response({"ok": True})
        sender = sanitize_display_text(str(body.get("name", "")), 32) or "Host"
        if action == "reaction":
            emoji = sanitize_display_text(str(body.get("emoji", "")), 8)
            if not emoji:
                return web.json_response({"error": "Missing emoji"}, status=400)
            payload = {"type": "reaction", "name": sender, "emoji": emoji}
            await ctx.room.broadcast_chat_or_reaction(payload)
            return web.json_response({"ok": True, "payload": payload})
        text = sanitize_display_text(str(body.get("text", "")), 240)
        if not text:
            return web.json_response({"error": "Empty chat message"}, status=400)
        if not ctx.room.chat_enabled:
            ctx.room.chat_enabled = True
            ctx.config.chat_enabled = True
            await ctx.save_config_async()
            await ctx.room.send_states()
            await ctx._push_room_and_state()
        payload = {
            "type": "chat",
            "id": secrets.token_hex(4),
            "name": sender,
            "is_host": True,
            "text": text,
            "ts": time.time(),
        }
        await ctx.room.broadcast_chat_or_reaction(payload)
        return web.json_response({"ok": True, "payload": payload})

    async def window_fullscreen(request: web.Request) -> web.Response:
        body = await _read_json(request)
        enabled = body.get("enabled", None)
        target: Optional[bool] = None if enabled is None else bool(enabled)
        if ctx.on_fullscreen is None:
            return web.json_response({"fullscreen": False, "native": False})
        res = bool(ctx.on_fullscreen(target))
        return web.json_response({"fullscreen": res, "native": True})

    async def admin_favicon(request: web.Request) -> web.Response:
        ico = resource_path("assets/icon.ico")
        if not ico.is_file():
            raise web.HTTPNotFound()
        return web.Response(body=ico.read_bytes(), content_type="image/x-icon")

    # ---- URL Video / Audio Downloader ----
    async def downloads_list(request: web.Request) -> web.Response:
        return web.json_response({
            "download_dir": str(ctx.get_download_dir()),
            "downloads": ctx.downloader.list_jobs(),
        })

    async def downloads_probe(request: web.Request) -> web.Response:
        body = await _read_json(request)
        url = str(body.get("url", ""))
        try:
            info = await asyncio.to_thread(probe_url_formats, url)
            return web.json_response(info)
        except DownloadValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def downloads_start(request: web.Request) -> web.Response:
        body = await _read_json(request)
        url = str(body.get("url", ""))
        mode = str(body.get("mode", "video"))
        quality = str(body.get("quality", "video_best"))
        title = str(body.get("title", ""))
        try:
            job = ctx.downloader.start_download(
                url=url,
                mode=mode,
                quality=quality,
                target_dir=ctx.get_download_dir(),
                title=title,
            )
            return web.json_response({"job": job.to_dict()})
        except DownloadValidationError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def downloads_cancel(request: web.Request) -> web.Response:
        jid = request.match_info["id"]
        job = ctx.downloader.cancel_job(jid)
        if job is None:
            return web.json_response({"error": "Download job not found"}, status=404)
        return web.json_response({"job": job.to_dict()})

    async def downloads_pick_folder(request: web.Request) -> web.Response:
        cb = ctx.ui_hooks.get("open_folder_dialog")
        if cb is None:
            return web.json_response({"error": "Folder picker unavailable in headless mode"}, status=400)
        folder = await asyncio.to_thread(cb)
        if not folder:
            return web.json_response({"cancelled": True, "download_dir": str(ctx.get_download_dir())})
        ctx.config.download_dir = str(Path(folder).resolve())
        await ctx.save_config_async()
        return web.json_response({"cancelled": False, "download_dir": ctx.config.download_dir})

    # Routes
    app.router.add_get("/", admin_index)
    app.router.add_get("/favicon.ico", admin_favicon)
    app.router.add_get("/static/admin/{filename}", admin_asset)
    app.router.add_get("/admin/ws", admin_ws)
    app.router.add_get("/admin/preview-ws", admin_preview_ws)
    app.router.add_get("/admin/remote-ws", admin_remote_ws)

    app.router.add_get("/api/bootstrap", get_bootstrap)
    app.router.add_post("/api/window/fullscreen", window_fullscreen)
    app.router.add_get("/api/remote_streams", get_remote_streams)
    app.router.add_post("/api/remote_streams", post_remote_streams)
    app.router.add_post("/api/dialog/open", dialog_open)
    app.router.add_post("/api/dialog/folder", dialog_folder)
    app.router.add_post("/api/files/add", files_add)
    app.router.add_post("/api/files/probe", files_probe)
    app.router.add_get("/api/thumb", get_thumb)
    app.router.add_get("/api/library", get_library)
    app.router.add_post("/api/library/scan", library_scan)
    app.router.add_post("/api/library/remove_root", library_remove_root)

    app.router.add_post("/api/playlist/play", playlist_play)
    app.router.add_post("/api/playlist/remove", playlist_remove)
    app.router.add_post("/api/playlist/reorder", playlist_reorder)
    app.router.add_post("/api/playlist/mode", playlist_mode)
    app.router.add_post("/api/playlist/clear", playlist_clear)

    app.router.add_post("/api/control", control_playback)
    app.router.add_post("/api/tracks/audio", set_audio_track)
    app.router.add_post("/api/tracks/subtitle", set_subtitle_track)

    app.router.add_post("/api/host", host_control)
    app.router.add_post("/api/clients/{id}/{action}", client_action)
    app.router.add_post("/api/room", room_settings)
    app.router.add_post("/api/chat", admin_chat_action)

    app.router.add_get("/api/netinfo", get_netinfo)
    app.router.add_put("/api/netinfo", put_netinfo)
    app.router.add_get("/api/qr.svg", get_qr_svg)
    app.router.add_get("/api/qr.png", get_qr_png)
    app.router.add_post("/api/qr/save", save_qr_dialog)

    app.router.add_get("/api/config", get_config)
    app.router.add_put("/api/config", put_config)
    app.router.add_post("/api/firewall/fix", fix_firewall)
    app.router.add_post("/api/system/action", system_action)
    app.router.add_get("/api/downloads", downloads_list)
    app.router.add_post("/api/downloads/probe", downloads_probe)
    app.router.add_post("/api/downloads/start", downloads_start)
    app.router.add_post("/api/downloads/{id}/cancel", downloads_cancel)
    app.router.add_post("/api/downloads/folder", downloads_pick_folder)
    return app


async def _read_json(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
