"""Room state, WebRTC peer connection management, host policy state machine, and viewer stats."""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse
import uuid
from collections import deque
from typing import Any, Callable, Optional

from aiortc import RTCPeerConnection, RTCRtpSender, RTCSessionDescription
from aiortc.codecs import h264, vpx

from broadcaster import Broadcaster, QueueTrack
from config import APP_NAME, VALID_HOST_POLICIES

logger = logging.getLogger(APP_NAME + ".room")

ADMIN_SENTINEL = "__admin__"


class HostPermissionError(ValueError):
    """Raised when a host assignment violates the active host policy."""


def apply_bitrate_limits(target_bps: int, cap_bps: int) -> None:
    """Update aiortc encoder global bitrate ceilings for new and active encoders."""
    cap = max(300_000, int(cap_bps))
    target = max(300_000, min(int(target_bps), cap))
    min_rate = min(500_000, target)
    for mod in (vpx, h264):
        mod.MIN_BITRATE = min_rate
        mod.DEFAULT_BITRATE = target
        mod.MAX_BITRATE = cap


def parse_device_label(ua: str) -> str:
    """Derive a clean human-readable device/browser label from a User-Agent string."""
    u = ua or ""
    low = u.lower()
    if not u:
        return "Unknown device"

    if "edg/" in low or "edge/" in low:
        browser = "Edge"
    elif "opr/" in low or "opera" in low:
        browser = "Opera"
    elif "firefox/" in low or "fxios" in low:
        browser = "Firefox"
    elif "chrome/" in low or "crios/" in low:
        browser = "Chrome"
    elif "safari/" in low:
        browser = "Safari"
    else:
        browser = "Browser"

    if "iphone" in low:
        os_name = "iPhone"
    elif "ipad" in low:
        os_name = "iPad"
    elif "android" in low:
        os_name = "Android"
    elif "windows" in low:
        os_name = "Windows"
    elif "mac os" in low or "macintosh" in low:
        os_name = "macOS"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = "Device"
    return f"{browser} · {os_name}"


def sanitize_display_text(text: str, max_len: int = 40) -> str:
    """Clean user-supplied display text (nicknames, chat) safely."""
    cleaned = "".join(ch for ch in (text or "") if ch >= " " and ch != "\x7f")
    return cleaned.strip()[:max_len]


def is_ws_origin_allowed(
    origin: Optional[str],
    request_host: str,
    *,
    require_origin: bool = False,
) -> bool:
    """
    Validate WebSocket Origin header against the request Host header
    to prevent Cross-Site WebSocket Hijacking (CSWSH).
    """
    if not origin:
        # Browsers always send Origin on cross-origin/browser WebSockets.
        return not require_origin
    low_origin = origin.strip().lower()
    if low_origin == "null":
        return False
    try:
        parsed = urllib.parse.urlparse(origin)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    req_host = (request_host or "").strip().lower()
    org_netloc = parsed.netloc.strip().lower()
    if not req_host:
        return False
    if org_netloc == req_host:
        return True
    # Normalize explicit default port (:80 for http, :443 for https)
    default_port = 80 if parsed.scheme == "http" else 443
    org_hostname = (parsed.hostname or "").lower()
    try:
        org_port = parsed.port or default_port
    except ValueError:
        return False
    req_parsed = urllib.parse.urlparse(f"{parsed.scheme}://{req_host}")
    req_hostname = (req_parsed.hostname or "").lower()
    try:
        req_port = req_parsed.port or default_port
    except ValueError:
        return False
    return bool(req_hostname and org_hostname and org_hostname == req_hostname and org_port == req_port)


class Client:
    """Represents a connected viewer or admin preview WebSocket + WebRTC peer."""

    def __init__(
        self,
        ws: Any,
        *,
        ip: str = "127.0.0.1",
        user_agent: str = "",
        name: str = "",
        is_admin_preview: bool = False,
        client_id: Optional[str] = None,
    ) -> None:
        self.id: str = client_id or uuid.uuid4().hex[:10]
        self.ws = ws
        self.pc: Optional[RTCPeerConnection] = None
        self.tracks: list[tuple[str, QueueTrack]] = []
        self.closed: bool = False
        self.is_admin_preview: bool = is_admin_preview
        self.ip: str = ip
        self.user_agent: str = user_agent
        self.device_label: str = "Admin Window" if is_admin_preview else parse_device_label(user_agent)
        self.name: str = sanitize_display_text(name, 32) or (
            "Admin Preview" if is_admin_preview else ""
        )
        self.joined_at: float = time.time()
        self.muted_chat: bool = False

        # Live WebRTC stats
        self._prev_bytes_sent: int = 0
        self._prev_stats_ts: float = time.monotonic()
        self.bitrate_kbps: float = 0.0
        self.rtt_ms: Optional[float] = None
        self.packet_loss_pct: Optional[float] = None


class RoomManager:
    """
    Manages connected clients, explicit host_id & host policies, room security
    (PIN, lock, bans, max viewers), WebRTC signaling, and viewer telemetry.
    """

    def __init__(
        self,
        broadcaster: Broadcaster,
        get_config: Callable[[], Any],
        on_log: Optional[Callable[[str, str, str, str], None]] = None,
        on_viewer_join: Optional[Callable[[Client], None]] = None,
        on_change: Optional[Callable[[], None]] = None,
        on_chat: Optional[Callable[[dict[str, Any]], Any]] = None,
    ) -> None:
        self.broadcaster = broadcaster
        self._get_config = get_config
        self._on_log = on_log
        self._on_viewer_join = on_viewer_join
        self._on_change = on_change
        self._on_chat = on_chat

        cfg = get_config()
        apply_bitrate_limits(cfg.target_bitrate, cfg.bitrate_cap)

        self.clients: dict[str, Client] = {}
        self.host_policy: str = cfg.host_policy if cfg.host_policy in VALID_HOST_POLICIES else "first_joiner"
        self.host_id: Optional[str] = ADMIN_SENTINEL if self.host_policy == "admin" else None
        self.let_everyone_control: bool = bool(cfg.let_everyone_control)
        self.pause_on_host_disconnect: bool = bool(cfg.pause_on_host_disconnect)

        self.locked: bool = False
        self.max_viewers: int = int(cfg.max_viewers)
        self.pin_enabled: bool = bool(cfg.pin_enabled)
        self.pin_code: str = str(cfg.pin_code or "1234")
        self.include_pin_in_link: bool = bool(cfg.include_pin_in_link)
        self.banned_ips: set[str] = set()
        self.chat_enabled: bool = bool(cfg.chat_enabled)
        self.chat_history: deque[dict[str, Any]] = deque(maxlen=50)
        self.scheduled_at: Optional[float] = None

        self._pin_failures: dict[str, list[float]] = {}
        self._viewer_seq: int = 0
        self._now_playing_title: str = ""
        self._has_subtitles: bool = False
        self._current_subtitle: str = ""
        self._last_host_reason: Optional[str] = None

    def _log(self, level: str, cat: str, msg: str, detail: str = "") -> None:
        if self._on_log is not None:
            self._on_log(level, cat, msg, detail)
        else:
            logger.info("[%s] %s", cat, msg)

    def _emit_change(self) -> None:
        if self._on_change is not None:
            self._on_change()

    # ---------- client queries ----------
    def viewer_clients(self) -> list[Client]:
        return [c for c in self.clients.values() if not c.is_admin_preview and not c.closed]

    def admin_preview_client(self) -> Optional[Client]:
        for c in self.clients.values():
            if c.is_admin_preview and not c.closed:
                return c
        return None

    def viewer_count(self) -> int:
        return len(self.viewer_clients())

    def set_now_playing_meta(self, title: str, has_subtitles: bool) -> None:
        self._now_playing_title = title
        self._has_subtitles = has_subtitles
        self._current_subtitle = ""

    def set_current_subtitle(self, text: str) -> None:
        self._current_subtitle = text

    # ---------- PIN rate-limiting & room gate ----------
    def check_join_allowed(self, ip: str) -> Optional[tuple[str, str]]:
        """Return (error_code, message) if IP is banned, room locked, or full; else None."""
        if ip in self.banned_ips:
            return ("banned", "Your IP has been banned from this room.")
        if self.locked:
            return ("room_locked", "Room is currently locked by the host.")
        if self.viewer_count() >= self.max_viewers:
            return ("room_full", f"Room is full (max {self.max_viewers} viewers).")
        return None

    def verify_pin(self, ip: str, candidate: str) -> tuple[bool, str]:
        """Verify room PIN with sliding-window rate limiting (5 fails / 60s per IP)."""
        if not self.pin_enabled:
            return True, ""
        now = time.monotonic()
        fails = [t for t in self._pin_failures.get(ip, []) if now - t < 60.0]
        if len(fails) >= 5:
            self._pin_failures[ip] = fails
            return False, "Too many incorrect PIN attempts. Wait a minute and try again."
        if (candidate or "").strip() == self.pin_code:
            self._pin_failures.pop(ip, None)
            return True, ""
        fails.append(now)
        self._pin_failures[ip] = fails
        return False, "Incorrect PIN."

    # ---------- Host Policy State Machine ----------
    def add_client(self, client: Client) -> None:
        was_empty = len(self.clients) == 0
        if not client.is_admin_preview and not client.name:
            self._viewer_seq += 1
            client.name = f"Viewer {self._viewer_seq}"

        self.clients[client.id] = client
        self.broadcaster.set_active(True)

        if was_empty and self.broadcaster.path is not None:
            # First connection after idle reset: start playing if not paused intentionally
            pass

        if client.is_admin_preview:
            if self.host_policy == "admin" or self.host_id == ADMIN_SENTINEL:
                self.host_id = client.id
        else:
            if self.host_policy == "first_joiner" and self.host_id is None:
                self.host_id = client.id
                self._last_host_reason = "promoted"
            self._log("info", "room", f"{client.name} joined ({client.ip}, {client.device_label})")
            if self._on_viewer_join is not None:
                self._on_viewer_join(client)

        self._emit_change()

    async def remove_client(self, client: Client) -> None:
        if client.closed:
            return
        client.closed = True
        self.clients.pop(client.id, None)

        for kind, track in client.tracks:
            self.broadcaster.tracks[kind].discard(track)
            track.stop()
        client.tracks.clear()

        if client.pc is not None:
            try:
                await client.pc.close()
            except Exception:
                pass
            client.pc = None

        was_host = self.host_id == client.id
        remaining_viewers = self.viewer_clients()

        if was_host:
            if self.host_policy == "first_joiner":
                if remaining_viewers:
                    self.host_id = remaining_viewers[0].id
                    self._last_host_reason = "promoted"
                    self._log(
                        "info",
                        "host",
                        f"{remaining_viewers[0].name} promoted to host",
                    )
                else:
                    self.host_id = None
            elif self.host_policy == "admin":
                ap = self.admin_preview_client()
                self.host_id = ap.id if ap else ADMIN_SENTINEL
            else:  # manual
                self.host_id = None

            if (
                self.pause_on_host_disconnect
                and remaining_viewers
                and not client.is_admin_preview
                and self.broadcaster.path is not None
            ):
                self.broadcaster.pause()
                self._log("info", "room", "Paused playback because host disconnected")

        if not client.is_admin_preview:
            self._log("info", "room", f"{client.name} left ({client.ip})")

        if not self.clients:
            self.broadcaster.set_active(False)
            if self.broadcaster.path is not None:
                self.broadcaster.play()
                self.broadcaster.seek(0.0)
        else:
            await self.send_states()

        self._emit_change()

    def set_host_policy(self, policy: str) -> str:
        if policy not in VALID_HOST_POLICIES:
            raise ValueError(f"Invalid host policy: {policy}")

        old_host_id = self.host_id
        self.host_policy = policy
        viewers = self.viewer_clients()
        ap = self.admin_preview_client()

        if policy == "admin":
            self.host_id = ap.id if ap else ADMIN_SENTINEL
            if old_host_id and old_host_id != self.host_id:
                self._last_host_reason = "admin_took"
        elif policy == "first_joiner":
            if (
                self.host_id is None
                or self.host_id == ADMIN_SENTINEL
                or self.host_id not in self.clients
            ):
                self.host_id = viewers[0].id if viewers else None
                if self.host_id:
                    self._last_host_reason = "promoted"
        elif policy == "manual":
            if self.host_id != ADMIN_SENTINEL and self.host_id not in self.clients:
                self.host_id = None

        self._log("info", "host", f"Host policy set to {policy}")
        self._emit_change()
        return self.host_policy

    def assign_host(self, target_id: str) -> Client:
        target = self.clients.get(target_id)
        if target is None or target.closed:
            raise KeyError(f"Client not found: {target_id}")
        if self.host_policy == "admin" and not target.is_admin_preview:
            raise HostPermissionError(
                "Cannot assign a viewer as host while Host Policy is 'Admin only'."
            )
        prev = self.host_id
        self.host_id = target.id
        if prev != target.id:
            self._last_host_reason = "assigned"
        self._log("info", "host", f"Host assigned to {target.name}")
        self._emit_change()
        return target

    def take_host(self) -> None:
        ap = self.admin_preview_client()
        new_id = ap.id if ap else ADMIN_SENTINEL
        if self.host_id != new_id:
            self._last_host_reason = "admin_took"
        self.host_id = new_id
        self._log("info", "host", "Admin took host")
        self._emit_change()

    def release_host(self) -> None:
        if self.host_policy == "admin":
            raise HostPermissionError("Cannot release host while Host Policy is 'Admin only'.")
        viewers = self.viewer_clients()
        if self.host_policy == "first_joiner":
            self.host_id = viewers[0].id if viewers else None
            if self.host_id:
                self._last_host_reason = "promoted"
        else:
            self.host_id = None
        self._log("info", "host", "Admin released host")
        self._emit_change()

    def can_client_control(self, client: Client) -> bool:
        return bool(
            client.is_admin_preview
            or self.let_everyone_control
            or (self.host_id is not None and client.id == self.host_id)
        )

    def handle_viewer_control(self, client: Client, data: dict[str, Any]) -> bool:
        """Apply a playback control message if the client is authorized."""
        if not self.can_client_control(client):
            return False
        if self.broadcaster.path is None:
            return False
        action = data.get("action")
        if action == "seek":
            self.broadcaster.seek(float(data.get("t", 0.0)))
            return True
        if action == "pause":
            self.broadcaster.pause()
            return True
        if action == "play":
            self.broadcaster.play()
            return True
        return False

    # ---------- Client moderation ----------
    async def kick_client(self, client_id: str, reason: str = "Removed by admin") -> bool:
        c = self.clients.get(client_id)
        if c is None or c.is_admin_preview:
            return False
        try:
            await c.ws.send_json({"type": "kicked", "reason": reason})
            await c.ws.close(code=4001, message=reason.encode("utf-8"))
        except Exception:
            pass
        await self.remove_client(c)
        self._log("warn", "room", f"Kicked {c.name} ({c.ip})")
        return True

    async def ban_client(self, client_id: str) -> Optional[str]:
        c = self.clients.get(client_id)
        if c is None or c.is_admin_preview:
            return None
        ip = c.ip
        self.banned_ips.add(ip)
        # Kick all connections from this IP
        for other in list(self.viewer_clients()):
            if other.ip == ip:
                await self.kick_client(other.id, "Your IP was banned by the admin.")
        self._log("warn", "room", f"Banned IP {ip}")
        self._emit_change()
        return ip

    async def kick_all(self) -> int:
        targets = list(self.viewer_clients())
        for c in targets:
            await self.kick_client(c.id, "Room cleared by admin.")
        return len(targets)

    def rename_client(self, client_id: str, new_name: str) -> Optional[str]:
        c = self.clients.get(client_id)
        if c is None:
            return None
        cleaned = sanitize_display_text(new_name, 32)
        if not cleaned:
            return None
        old = c.name
        c.name = cleaned
        self._log("info", "room", f"Renamed {old} -> {cleaned}")
        self._emit_change()
        return cleaned

    def toggle_mute_chat(self, client_id: str, muted: Optional[bool] = None) -> Optional[bool]:
        c = self.clients.get(client_id)
        if c is None or c.is_admin_preview:
            return None
        c.muted_chat = (not c.muted_chat) if muted is None else bool(muted)
        self._emit_change()
        return c.muted_chat

    # ---------- State & Subtitle broadcast ----------
    def _current_mode(self) -> str:
        if self.broadcaster.path is not None:
            return "playing"
        if self.scheduled_at is not None and self.scheduled_at > time.time():
            return "scheduled"
        return "lobby"

    def build_state_payload(self, client: Client) -> dict[str, Any]:
        is_host = self.host_id is not None and client.id == self.host_id
        mode = self._current_mode()
        return {
            "type": "state",
            "mode": mode,
            "title": self._now_playing_title,
            "pos": self.broadcaster.position,
            "paused": self.broadcaster.paused,
            "duration": self.broadcaster.duration,
            "host": is_host,
            "can_control": self.can_client_control(client),
            "everyone_control": self.let_everyone_control,
            "host_policy": self.host_policy,
            "viewers": self.viewer_count(),
            "has_video": self.broadcaster.has_video,
            "has_audio": self.broadcaster.has_audio,
            "has_subtitles": self._has_subtitles,
            "scheduled_at": self.scheduled_at,
            "chat_enabled": self.chat_enabled,
            "name": client.name,
            "muted_chat": client.muted_chat,
        }

    async def send_states(self, *, host_reason: Optional[str] = None) -> None:
        reason = host_reason or self._last_host_reason
        self._last_host_reason = None
        for c in list(self.clients.values()):
            if c.closed:
                continue
            payload = self.build_state_payload(c)
            if reason:
                payload["host_reason"] = reason
            try:
                await c.ws.send_json(payload)
            except Exception:
                pass

    async def broadcast_subtitle(self, text: str) -> None:
        self._current_subtitle = text
        msg = {"type": "subtitle", "text": text}
        for c in list(self.clients.values()):
            if c.closed:
                continue
            try:
                await c.ws.send_json(msg)
            except Exception:
                pass

    async def broadcast_chat_or_reaction(self, payload: dict[str, Any]) -> None:
        if payload.get("type") == "chat":
            self.chat_history.append(payload)
        for c in list(self.clients.values()):
            if c.closed:
                continue
            try:
                await c.ws.send_json(payload)
            except Exception:
                pass
        if self._on_chat is not None:
            try:
                res = self._on_chat(payload)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    async def clear_chat(self) -> None:
        self.chat_history.clear()
        payload = {"type": "chat_cleared"}
        for c in list(self.clients.values()):
            if c.closed:
                continue
            try:
                await c.ws.send_json(payload)
            except Exception:
                pass
        if self._on_chat is not None:
            try:
                res = self._on_chat(payload)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    # ---------- WebRTC Signaling ----------
    async def handle_offer(self, client: Client, data: dict[str, Any]) -> None:
        cfg = self._get_config()
        apply_bitrate_limits(cfg.target_bitrate, cfg.bitrate_cap)

        # Clean up previous PeerConnection if client re-offers
        if client.pc is not None:
            for kind, track in client.tracks:
                self.broadcaster.tracks[kind].discard(track)
                track.stop()
            client.tracks.clear()
            try:
                await client.pc.close()
            except Exception:
                pass

        pc = RTCPeerConnection()
        client.pc = pc

        @pc.on("connectionstatechange")
        async def on_state() -> None:
            if pc.connectionState in ("failed", "closed"):
                await self.remove_client(client)

        # Always attach both video & audio QueueTracks so hot-swaps never need renegotiation
        vt = QueueTrack("video", 3)
        self.broadcaster.tracks["video"].add(vt)
        client.tracks.append(("video", vt))
        pc.addTrack(vt)

        at = QueueTrack("audio", 25)
        self.broadcaster.tracks["audio"].add(at)
        client.tracks.append(("audio", at))
        pc.addTrack(at)

        await pc.setRemoteDescription(
            RTCSessionDescription(sdp=data["sdp"], type="offer")
        )

        # Prefer H.264 with fallback when USE_H264 is enabled
        if cfg.use_h264:
            try:
                codecs = RTCRtpSender.getCapabilities("video").codecs
                h264_codecs = [c for c in codecs if c.mimeType == "video/H264"]
                others = [c for c in codecs if c.mimeType != "video/H264"]
                for tr in pc.getTransceivers():
                    if tr.kind == "video" and h264_codecs:
                        tr.setCodecPreferences(h264_codecs + others)
            except Exception as exc:
                logger.warning("Codec preference failed, falling back: %s", exc)

        await pc.setLocalDescription(await pc.createAnswer())
        await client.ws.send_json({"type": "answer", "sdp": pc.localDescription.sdp})
        await self.send_states()
        if self._current_subtitle:
            try:
                await client.ws.send_json({"type": "subtitle", "text": self._current_subtitle})
            except Exception:
                pass

    def update_live_encoders_bitrate(self, target_bps: int, cap_bps: int) -> None:
        """Apply updated bitrate cap to aiortc globals and existing video senders."""
        apply_bitrate_limits(target_bps, cap_bps)
        for c in list(self.clients.values()):
            if not c.pc or c.closed:
                continue
            for sender in c.pc.getSenders():
                if sender.track and sender.track.kind == "video":
                    enc = getattr(sender, "_RTCRtpSender__encoder", None)
                    if enc is not None and hasattr(enc, "target_bitrate"):
                        try:
                            enc.target_bitrate = target_bps
                        except Exception:
                            pass

    # ---------- Telemetry ----------
    def _serialize_client(self, c: Client) -> dict[str, Any]:
        return {
            "id": c.id,
            "name": c.name,
            "ip": c.ip,
            "device": c.device_label,
            "role": "host" if c.id == self.host_id else "viewer",
            "is_host": c.id == self.host_id,
            "joined_at": c.joined_at,
            "bitrate_kbps": c.bitrate_kbps,
            "rtt_ms": c.rtt_ms,
            "packet_loss_pct": c.packet_loss_pct,
            "muted_chat": c.muted_chat,
        }

    async def collect_stats(self) -> list[dict[str, Any]]:
        """Query aiortc getStats() for each connected viewer and compute bitrate/RTT/loss."""
        now = time.monotonic()
        results: list[dict[str, Any]] = []
        for c in list(self.viewer_clients()):
            if c.pc is not None and not c.closed:
                try:
                    report = await c.pc.getStats()
                    total_bytes = 0
                    rtt_vals: list[float] = []
                    loss_vals: list[float] = []
                    for stat in report.values():
                        st_type = getattr(stat, "type", "")
                        if st_type == "outbound-rtp":
                            total_bytes += int(getattr(stat, "bytesSent", 0) or 0)
                        elif st_type == "remote-inbound-rtp":
                            rtt = getattr(stat, "roundTripTime", None)
                            fl = getattr(stat, "fractionLost", None)
                            if rtt is not None:
                                rtt_vals.append(float(rtt) * 1000.0)
                            if fl is not None:
                                loss_vals.append(float(fl) * 100.0)
                    dt = max(0.1, now - c._prev_stats_ts)
                    delta = max(0, total_bytes - c._prev_bytes_sent)
                    if c._prev_bytes_sent > 0:
                        c.bitrate_kbps = round((delta * 8.0) / dt / 1000.0, 1)
                    c._prev_bytes_sent = total_bytes
                    c._prev_stats_ts = now
                    c.rtt_ms = round(sum(rtt_vals) / len(rtt_vals), 1) if rtt_vals else None
                    c.packet_loss_pct = round(max(loss_vals), 2) if loss_vals else None
                except Exception:
                    pass

            results.append(self._serialize_client(c))
        return results

    def admin_summary(self) -> dict[str, Any]:
        ap = self.admin_preview_client()
        return {
            "host_id": self.host_id,
            "host_policy": self.host_policy,
            "admin_is_host": bool(
                self.host_id == ADMIN_SENTINEL or (ap is not None and self.host_id == ap.id)
            ),
            "let_everyone_control": self.let_everyone_control,
            "pause_on_host_disconnect": self.pause_on_host_disconnect,
            "locked": self.locked,
            "max_viewers": self.max_viewers,
            "pin_enabled": self.pin_enabled,
            "pin_code": self.pin_code,
            "include_pin_in_link": self.include_pin_in_link,
            "banned_ips": sorted(self.banned_ips),
            "chat_enabled": self.chat_enabled,
            "scheduled_at": self.scheduled_at,
            "viewer_count": self.viewer_count(),
            "viewers": [self._serialize_client(c) for c in self.viewer_clients()],
            "preview_connected": ap is not None,
        }
