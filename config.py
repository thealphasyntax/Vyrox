"""Configuration, persistent paths, and logging setup for WatchTogether."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Optional

APP_NAME = "WatchTogether"
DISPLAY_NAME = "VYROX"
APP_VERSION = "1.0.0"

QUALITY_PRESETS: dict[str, dict[str, Any]] = {
    "low": {
        "max_width": 640,
        "max_height": 360,
        "max_fps": 24,
        "bitrate_cap": 2_500_000,
        "target_bitrate": 1_200_000,
    },
    "balanced": {
        "max_width": 854,
        "max_height": 540,
        "max_fps": 30,
        "bitrate_cap": 8_000_000,
        "target_bitrate": 3_000_000,
    },
    "high": {
        "max_width": 1280,
        "max_height": 720,
        "max_fps": 30,
        "bitrate_cap": 12_000_000,
        "target_bitrate": 5_000_000,
    },
}

VALID_HOST_POLICIES = ("first_joiner", "admin", "manual")
VALID_LOOP_MODES = ("off", "one", "all")


def resource_path(relative_path: str) -> Path:
    """Resolve a bundled resource path in both dev and PyInstaller frozen builds."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    else:
        base = Path(__file__).resolve().parent
    return (base / relative_path).resolve()


def get_data_dir() -> Path:
    """Return the persistent user data directory (%APPDATA%\\WatchTogether on Windows)."""
    override = os.environ.get("WATCHTOGETHER_DATA_DIR")
    if override:
        base = Path(override)
    elif os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        base = Path(appdata) / APP_NAME
    else:
        base = Path.home() / f".{APP_NAME.lower()}"
    base.mkdir(parents=True, exist_ok=True)
    (base / "logs").mkdir(parents=True, exist_ok=True)
    (base / "thumbs").mkdir(parents=True, exist_ok=True)
    return base


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON atomically via a temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    data = json.dumps(payload, indent=2, ensure_ascii=False)
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)


_CONFIG_SAVE_LOCK = threading.Lock()


@dataclass
class AppConfig:
    """Persistent application settings stored in config.json."""

    # Stream encoding & playback settings (live-applicable where marked)
    max_width: int = 854
    max_height: int = 540
    max_fps: int = 30
    use_h264: bool = True
    use_gpu: bool = True
    late_drop: float = 0.15
    bitrate_cap: int = 8_000_000
    target_bitrate: int = 3_000_000

    # Server network settings (restart or explicit rebind)
    port: int = 8080
    bind_address: str = "0.0.0.0"
    allow_remote_admin: bool = False
    remote_admin_port: int = 8081
    selected_ip: str = ""
    manual_host: str = ""

    # Host / Room rules
    host_policy: str = "first_joiner"
    let_everyone_control: bool = False
    pause_on_host_disconnect: bool = False
    max_viewers: int = 5
    pin_enabled: bool = False
    pin_code: str = "1234"
    include_pin_in_link: bool = False
    chat_enabled: bool = True

    # Desktop shell & UI preferences
    minimize_to_tray: bool = True
    notify_on_join: bool = True
    start_with_windows: bool = False
    theme: str = "dark"
    first_run_done: bool = False
    window_width: int = 1260
    window_height: int = 820
    window_x: Optional[int] = None
    window_y: Optional[int] = None

    # Library & resume state
    library_folders: list[str] = field(default_factory=list)
    download_dir: str = ""
    last_file: str = ""
    last_position: float = 0.0
    last_title: str = ""
    last_audio_idx: int = 0
    loop_mode: str = "off"
    shuffle: bool = False
    reset_when_guests_leave: bool = False
    recent_streams: list[dict[str, Any]] = field(default_factory=list)

    def clamp_and_normalize(self) -> None:
        """Normalize config values into safe bounds."""
        self.max_width = max(320, min(int(self.max_width), 3840))
        self.max_height = max(240, min(int(self.max_height), 2160))
        self.max_fps = max(10, min(int(self.max_fps), 60))
        self.use_h264 = bool(self.use_h264)
        self.use_gpu = bool(self.use_gpu)
        self.late_drop = max(0.03, min(float(self.late_drop), 2.0))
        self.bitrate_cap = max(300_000, min(int(self.bitrate_cap), 25_000_000))
        self.target_bitrate = max(300_000, min(int(self.target_bitrate), self.bitrate_cap))
        self.port = max(1, min(int(self.port), 65535))
        self.remote_admin_port = max(1, min(int(self.remote_admin_port), 65535))
        self.bind_address = (self.bind_address or "0.0.0.0").strip() or "0.0.0.0"
        if self.host_policy not in VALID_HOST_POLICIES:
            self.host_policy = "first_joiner"
        if self.loop_mode not in VALID_LOOP_MODES:
            self.loop_mode = "off"
        self.max_viewers = max(1, min(int(self.max_viewers), 50))
        self.theme = "light" if self.theme == "light" else "dark"
        self.window_width = max(640, int(self.window_width))
        self.window_height = max(480, int(self.window_height))
        self.pin_code = str(self.pin_code or "").strip()[:16] or "1234"
        self.last_position = max(0.0, float(self.last_position or 0.0))
        self.last_audio_idx = max(0, int(self.last_audio_idx or 0))
        self.reset_when_guests_leave = bool(self.reset_when_guests_leave)
        if not isinstance(self.recent_streams, list):
            self.recent_streams = []
        else:
            cleaned_streams: list[dict[str, Any]] = []
            for item in self.recent_streams[:20]:
                if isinstance(item, dict) and str(item.get("url", "")).strip():
                    cleaned_streams.append({
                        "url": str(item.get("url", "")).strip()[:256],
                        "label": str(item.get("label", "")).strip()[:80],
                        "nickname": str(item.get("nickname", "")).strip()[:32],
                        "last_joined": float(item.get("last_joined", 0.0) or 0.0),
                    })
            self.recent_streams = cleaned_streams

    @classmethod
    def load(cls, data_dir: Optional[Path] = None) -> "AppConfig":
        """Load config.json from data_dir, creating defaults if missing or corrupt."""
        d = data_dir or get_data_dir()
        cfg_path = d / "config.json"
        cfg = cls()
        if cfg_path.exists():
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    valid_keys = {f.name for f in cfg.__dataclass_fields__.values()}
                    for k, v in raw.items():
                        if k in valid_keys:
                            setattr(cfg, k, v)
            except Exception:
                logging.getLogger(APP_NAME).warning(
                    "Failed to parse config.json, using defaults", exc_info=True
                )
        cfg.clamp_and_normalize()
        if not cfg_path.exists():
            cfg.save(d)
        return cfg

    def save(self, data_dir: Optional[Path] = None) -> None:
        """Persist configuration atomically to config.json."""
        with _CONFIG_SAVE_LOCK:
            self.clamp_and_normalize()
            d = data_dir or get_data_dir()
            atomic_write_json(d / "config.json", asdict(self))

    def to_public_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of config."""
        return asdict(self)


class EventLogStore:
    """Thread-safe ring buffer of structured application events for the UI."""

    def __init__(self, maxlen: int = 300) -> None:
        self._lock = threading.Lock()
        self._items: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    def add_listener(self, cb: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._listeners.append(cb)

    def append(
        self,
        level: str,
        category: str,
        message: str,
        detail: str = "",
        *,
        mirror_to_logger: bool = True,
    ) -> dict[str, Any]:
        entry = {
            "id": uuid.uuid4().hex[:10],
            "ts": time.time(),
            "level": level.lower(),
            "category": category,
            "message": message,
            "detail": detail,
        }
        with self._lock:
            self._items.append(entry)
            listeners = list(self._listeners)
        if mirror_to_logger:
            lvl_map = {
                "debug": logging.DEBUG,
                "info": logging.INFO,
                "warn": logging.WARNING,
                "warning": logging.WARNING,
                "error": logging.ERROR,
                "critical": logging.CRITICAL,
            }
            lg = logging.getLogger(f"{APP_NAME}.{category}")
            msg_full = f"{message}\n{detail}" if detail else message
            lg.log(lvl_map.get(entry["level"], logging.INFO), "%s", msg_full, extra={"from_store": True})
        for cb in listeners:
            try:
                cb(entry)
            except Exception:
                pass
        return entry

    def recent(self, limit: int = 150) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._items)[-limit:]


class _EventBridgeHandler(logging.Handler):
    """Forwards Python logging records into EventLogStore."""

    def __init__(self, store: EventLogStore) -> None:
        super().__init__(level=logging.INFO)
        self.store = store

    def emit(self, record: logging.LogRecord) -> None:
        if getattr(record, "from_store", False):
            return
        try:
            detail = ""
            if record.exc_info:
                detail = self.formatException(record.exc_info)
            self.store.append(
                level=record.levelname,
                category=record.name,
                message=record.getMessage(),
                detail=detail,
                mirror_to_logger=False,
            )
        except Exception:
            pass


def setup_logging(data_dir: Optional[Path] = None) -> tuple[logging.Logger, EventLogStore]:
    """Configure rotating file logging and live UI event buffer."""
    d = data_dir or get_data_dir()
    log_file = d / "logs" / "watchtogether.log"
    store = EventLogStore()

    root = logging.getLogger(APP_NAME)
    root.setLevel(logging.INFO)
    root.handlers.clear()

    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    fh = RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    if sys.stderr is not None and hasattr(sys.stderr, "write"):
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)

    root.addHandler(_EventBridgeHandler(store))
    return root, store
