"""Media probing, path canonicalization, thumbnails, subtitles, library, and playlist logic."""

from __future__ import annotations

import bisect
import hashlib
import html
import logging
import os
import random
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

import av
from PIL import Image, ImageDraw

from config import APP_NAME, VALID_LOOP_MODES, atomic_write_json

logger = logging.getLogger(APP_NAME + ".media")

VIDEO_MEDIA_EXTS = {
    ".mp4",
    ".mkv",
    ".webm",
    ".mov",
    ".avi",
    ".m4v",
    ".ts",
    ".m2ts",
    ".flv",
    ".wmv",
    ".mpg",
    ".mpeg",
    ".ogv",
    ".3gp",
}
AUDIO_MEDIA_EXTS = {
    ".mp3",
    ".aac",
    ".flac",
    ".ogg",
    ".opus",
    ".wav",
    ".m4a",
}
ALLOWED_MEDIA_EXTS = VIDEO_MEDIA_EXTS | AUDIO_MEDIA_EXTS


def resolve_launch_media_args(raw_args: Sequence[str]) -> list[str]:
    """Filter CLI / Explorer Open-With arguments into resolved existing media file paths."""
    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_args:
        s = str(raw or "").strip().strip('"')
        if not s:
            continue
        if s.lower().startswith("file://"):
            try:
                parsed = urllib.parse.urlparse(s)
                if parsed.scheme.lower() == "file":
                    s = urllib.request.url2pathname(urllib.parse.unquote(parsed.path))
            except Exception:
                continue
        if (s.startswith("-") or s.startswith("/")) and not Path(s).is_file():
            continue
        try:
            p = Path(s).resolve()
        except OSError:
            continue
        if p.is_file() and p.suffix.lower() in ALLOWED_MEDIA_EXTS:
            key = os.path.normcase(str(p))
            if key not in seen:
                seen.add(key)
                resolved.append(str(p))
    return resolved
ALLOWED_SUBTITLE_EXTS = {".srt", ".vtt"}
TEXT_SUBTITLE_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}

_WINDOWS_DEVICE_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class PathValidationError(ValueError):
    """Raised when a path fails canonicalization, traversal, or extension checks."""


class MediaProbeError(RuntimeError):
    """Raised when a media file cannot be opened or contains no playable streams."""


def _check_basic_path_safety(raw: str | Path) -> str:
    s = os.fspath(raw) if isinstance(raw, Path) else str(raw or "")
    s = s.strip()
    if not s:
        raise PathValidationError("Empty path")
    if "\x00" in s:
        raise PathValidationError("Null byte in path")
    if s.startswith("\\\\?\\") or s.startswith("\\\\.\\"):
        raise PathValidationError("Device namespace paths are not allowed")
    # Check Windows reserved device names on any segment
    for part in Path(s).parts:
        stem = Path(part).stem.upper()
        if stem in _WINDOWS_DEVICE_NAMES:
            raise PathValidationError(f"Reserved device name in path: {part}")
    return s


def resolve_within_root(
    root: str | Path,
    target: str | Path,
    *,
    must_exist: bool = True,
) -> Path:
    """
    Resolve `target` relative to `root` and guarantee it cannot escape `root`.
    Blocks `..` traversal, absolute drive jumps, UNC paths, and symlink escapes.
    """
    raw_target = _check_basic_path_safety(target)
    if raw_target.startswith("\\\\") or raw_target.startswith("//"):
        raise PathValidationError("UNC network paths are not allowed inside root")

    # Reject Windows drive-relative paths like "C:foo.mkv"
    if len(raw_target) >= 2 and raw_target[1] == ":" and (len(raw_target) == 2 or raw_target[2] not in ("\\", "/")):
        raise PathValidationError("Drive-relative paths are not allowed")

    root_resolved = Path(root).resolve(strict=True)
    cand = Path(raw_target)
    if cand.is_absolute():
        resolved = cand.resolve(strict=must_exist)
    else:
        resolved = (root_resolved / cand).resolve(strict=must_exist)

    if not resolved.is_relative_to(root_resolved):
        raise PathValidationError(f"Path escapes allowed root: {raw_target}")
    return resolved


def is_within_allowed_roots(
    raw_path: str | Path,
    allowed_roots: Sequence[str | Path],
    *,
    must_exist: bool = True,
) -> Path:
    """Resolve an absolute path and verify it resides inside at least one allowed root."""
    s = _check_basic_path_safety(raw_path)
    p = Path(s)
    if not p.is_absolute():
        raise PathValidationError("Path must be absolute")
    resolved = p.resolve(strict=must_exist)
    for root in allowed_roots:
        try:
            root_res = Path(root).resolve(strict=False)
        except OSError:
            continue
        if resolved.is_relative_to(root_res):
            return resolved
    raise PathValidationError(f"Path is outside allowed folders: {resolved}")


def validate_media_file(
    raw_path: str | Path,
    allowed_roots: Optional[Sequence[str | Path]] = None,
) -> Path:
    """Canonicalize and validate a local media file path."""
    s = _check_basic_path_safety(raw_path)
    p = Path(s)
    if not p.is_absolute():
        raise PathValidationError("Media file path must be absolute")
    try:
        resolved = p.resolve(strict=True)
    except OSError as exc:
        raise PathValidationError(f"File not found: {s}") from exc

    if allowed_roots is not None:
        resolved = is_within_allowed_roots(resolved, allowed_roots, must_exist=True)

    if not resolved.is_file():
        raise PathValidationError(f"Not a file: {resolved}")
    if resolved.suffix.lower() not in ALLOWED_MEDIA_EXTS:
        raise PathValidationError(f"Unsupported file extension: {resolved.suffix or '(none)'}")
    return resolved


def sanitize_filename(name: str, max_len: int = 180) -> str:
    """Sanitize a filename safely across ASCII/Unicode/long names."""
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base)
    stem, ext = os.path.splitext(base)
    stem = stem.strip(" .") or "media"
    if stem.upper() in _WINDOWS_DEVICE_NAMES:
        stem = f"_{stem}"
    if len(stem) + len(ext) > max_len:
        keep = max(1, max_len - len(ext))
        stem = stem[:keep]
    return f"{stem}{ext}"


def _is_attached_pic(stream: Any) -> bool:
    disp = getattr(stream, "disposition", 0)
    try:
        disp_enum = getattr(av.stream, "Disposition", None)
        if disp_enum is not None and hasattr(disp_enum, "attached_pic"):
            return bool(int(disp) & int(disp_enum.attached_pic))
    except Exception:
        pass
    return False


def primary_video_streams(container: av.container.InputContainer) -> list[Any]:
    """Return actual video streams, excluding attached cover-art pictures."""
    return [s for s in container.streams.video if not _is_attached_pic(s)]


def attached_pic_streams(container: av.container.InputContainer) -> list[Any]:
    """Return attached cover-art picture streams."""
    return [s for s in container.streams.video if _is_attached_pic(s)]


def find_sidecar_subtitles(media_path: Path) -> list[dict[str, Any]]:
    """Find matching .srt / .vtt sidecar subtitle files alongside a video file."""
    results: list[dict[str, Any]] = []
    parent = media_path.parent
    stem_low = media_path.stem.lower()
    try:
        entries = list(parent.iterdir())
    except OSError:
        return results

    for item in sorted(entries, key=lambda p: p.name.lower()):
        if not item.is_file():
            continue
        ext = item.suffix.lower()
        if ext not in ALLOWED_SUBTITLE_EXTS:
            continue
        sub_stem = item.stem.lower()
        if sub_stem == stem_low or sub_stem.startswith(stem_low + ".") or sub_stem.startswith(stem_low + "_"):
            lang = item.stem[len(media_path.stem):].lstrip("._-") or "Sidecar"
            results.append({
                "source": "sidecar",
                "path": str(item.resolve()),
                "label": f"{item.name} ({lang})" if lang != "Sidecar" else item.name,
                "language": lang,
                "codec": ext.lstrip("."),
                "supported": True,
            })
    return results


@dataclass
class MediaInfo:
    path: str
    title: str
    duration: float
    size_bytes: int
    format_name: str
    has_video: bool
    has_audio: bool
    width: int
    height: int
    display_width: int
    display_height: int
    video_codec: str
    fps: float
    audio_tracks: list[dict[str, Any]]
    subtitle_tracks: list[dict[str, Any]]
    sidecar_subtitles: list[dict[str, Any]]
    thumb_key: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_thumb_key(resolved_path: Path) -> str:
    st = resolved_path.stat()
    raw = f"{str(resolved_path).lower()}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def probe_media(raw_path: str | Path, allowed_roots: Optional[Sequence[str | Path]] = None) -> MediaInfo:
    """Validate and probe a media file using PyAV."""
    resolved = validate_media_file(raw_path, allowed_roots=allowed_roots)
    try:
        st = resolved.stat()
        with av.open(str(resolved)) as container:
            duration = float(container.duration) / 1_000_000 if container.duration else 0.0
            fmt_name = getattr(container.format, "name", "") or ""
            v_streams = primary_video_streams(container)
            a_streams = list(container.streams.audio)
            s_streams = list(getattr(container.streams, "subtitles", []) or [])

            if not v_streams and not a_streams:
                raise MediaProbeError("File contains neither video nor audio streams")

            width = height = display_w = display_h = 0
            v_codec = ""
            fps = 0.0
            if v_streams:
                vs = v_streams[0]
                cc = getattr(vs, "codec_context", None)
                width = int(getattr(vs, "width", 0) or getattr(cc, "width", 0) or 0)
                height = int(getattr(vs, "height", 0) or getattr(cc, "height", 0) or 0)
                v_codec = str(getattr(cc, "name", "") or "")
                sar = getattr(vs, "sample_aspect_ratio", None) or getattr(cc, "sample_aspect_ratio", None)
                try:
                    sar_f = float(sar) if sar else 1.0
                except Exception:
                    sar_f = 1.0
                if sar_f <= 0:
                    sar_f = 1.0
                display_w = int(round(width * sar_f)) if width else 0
                display_h = height
                rate = getattr(vs, "average_rate", None) or getattr(vs, "guessed_rate", None)
                try:
                    fps = round(float(rate), 2) if rate else 0.0
                except Exception:
                    fps = 0.0

            audio_tracks = []
            for idx, aus in enumerate(a_streams):
                cc = getattr(aus, "codec_context", None)
                meta = getattr(aus, "metadata", None) or {}
                lang = meta.get("language") or meta.get("LANGUAGE") or ""
                title = meta.get("title") or meta.get("TITLE") or ""
                codec = str(getattr(cc, "name", "") or "")
                channels = int(getattr(cc, "channels", 0) or 0)
                sr = int(getattr(cc, "sample_rate", 0) or 0)
                label_parts = [f"Track {idx + 1}"]
                if lang:
                    label_parts.append(lang.upper())
                if title:
                    label_parts.append(title)
                if codec:
                    label_parts.append(codec.upper())
                audio_tracks.append({
                    "index": idx,
                    "stream_index": aus.index,
                    "language": lang,
                    "title": title,
                    "codec": codec,
                    "channels": channels,
                    "sample_rate": sr,
                    "label": " · ".join(label_parts),
                })

            subtitle_tracks = []
            for idx, ss in enumerate(s_streams):
                cc = getattr(ss, "codec_context", None)
                meta = getattr(ss, "metadata", None) or {}
                codec = str(getattr(cc, "name", "") or "").lower()
                lang = meta.get("language") or meta.get("LANGUAGE") or ""
                title = meta.get("title") or meta.get("TITLE") or ""
                supported = codec in TEXT_SUBTITLE_CODECS
                label_parts = [f"Sub {idx + 1}"]
                if lang:
                    label_parts.append(lang.upper())
                if title:
                    label_parts.append(title)
                if not supported and codec:
                    label_parts.append(f"{codec} (bitmap unsupported)")
                subtitle_tracks.append({
                    "source": "embedded",
                    "index": idx,
                    "stream_index": ss.index,
                    "language": lang,
                    "title": title,
                    "codec": codec,
                    "supported": supported,
                    "label": " · ".join(label_parts),
                })

        sidecars = find_sidecar_subtitles(resolved)
        return MediaInfo(
            path=str(resolved),
            title=resolved.stem,
            duration=duration,
            size_bytes=st.st_size,
            format_name=fmt_name,
            has_video=bool(v_streams),
            has_audio=bool(a_streams),
            width=width,
            height=height,
            display_width=display_w,
            display_height=display_h,
            video_codec=v_codec,
            fps=fps,
            audio_tracks=audio_tracks,
            subtitle_tracks=subtitle_tracks,
            sidecar_subtitles=sidecars,
            thumb_key=compute_thumb_key(resolved),
        )
    except (PathValidationError, MediaProbeError):
        raise
    except Exception as exc:
        raise MediaProbeError(f"Unsupported or unreadable media file: {exc}") from exc


def _create_audio_placeholder_thumb(dest: Path) -> None:
    img = Image.new("RGB", (320, 180), (22, 26, 36))
    draw = ImageDraw.Draw(img)
    draw.ellipse((124, 54, 196, 126), outline=(105, 165, 255), width=4)
    draw.polygon([(152, 74), (152, 106), (178, 90)], fill=(105, 165, 255))
    img.save(dest, format="JPEG", quality=85)


def get_or_create_thumbnail(
    raw_path: str | Path,
    thumb_dir: Path,
    *,
    thumb_key: Optional[str] = None,
) -> Path:
    """Return path to cached JPEG thumbnail, generating it with PyAV if needed."""
    resolved = Path(raw_path).resolve(strict=True)
    key = thumb_key or compute_thumb_key(resolved)
    thumb_dir.mkdir(parents=True, exist_ok=True)
    dest = thumb_dir / f"{key}.jpg"
    if dest.exists() and dest.stat().st_size > 0:
        return dest

    tmp = dest.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}.jpg")
    try:
        with av.open(str(resolved)) as container:
            v_streams = primary_video_streams(container)
            pic_streams = attached_pic_streams(container)
            chosen = v_streams[0] if v_streams else (pic_streams[0] if pic_streams else None)

            if chosen is None:
                _create_audio_placeholder_thumb(tmp)
                os.replace(tmp, dest)
                return dest

            dur = float(container.duration) / 1_000_000 if container.duration else 0.0
            if v_streams and dur > 3.0:
                target_sec = min(max(dur * 0.1, 2.0), 25.0)
                try:
                    container.seek(int(target_sec * 1_000_000))
                except Exception:
                    pass

            best_img: Optional[Image.Image] = None
            decoded_count = 0
            for pkt in container.demux(chosen):
                for frame in pkt.decode():
                    decoded_count += 1
                    img = frame.to_image()
                    best_img = img
                    # Skip completely black frames if possible
                    extrema = img.convert("L").getextrema()
                    if extrema[1] > 18 or decoded_count >= 6:
                        break
                if best_img is not None and decoded_count >= 1:
                    extrema = best_img.convert("L").getextrema()
                    if extrema[1] > 18 or decoded_count >= 6:
                        break

            if best_img is None and v_streams and dur > 0:
                container.seek(0)
                for pkt in container.demux(chosen):
                    for frame in pkt.decode():
                        best_img = frame.to_image()
                        break
                    if best_img is not None:
                        break

            if best_img is None:
                _create_audio_placeholder_thumb(tmp)
            else:
                sar = getattr(chosen, "sample_aspect_ratio", None)
                try:
                    sar_f = float(sar) if sar else 1.0
                except Exception:
                    sar_f = 1.0
                if sar_f <= 0:
                    sar_f = 1.0
                dw = max(1, int(round(best_img.width * sar_f)))
                dh = max(1, best_img.height)
                scale = min(1.0, 320.0 / dw, 180.0 / dh)
                tw = max(2, int(round(dw * scale)))
                th = max(2, int(round(dh * scale)))
                resized = best_img.convert("RGB").resize((tw, th), Image.Resampling.LANCZOS)
                resized.save(tmp, format="JPEG", quality=82)

        os.replace(tmp, dest)
        return dest
    except Exception:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        _create_audio_placeholder_thumb(dest)
        return dest


# ---------------- Subtitles (.srt / .vtt / embedded) ----------------

@dataclass(frozen=True)
class SubtitleCue:
    start: float
    end: float
    text: str


_TIME_RE = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})[,.](\d{1,3})")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_TAG_RE = re.compile(r"\{[^}]*\}")


def _parse_timestamp(raw: str) -> Optional[float]:
    m = _TIME_RE.search(raw.strip())
    if not m:
        return None
    h = int(m.group(1) or 0)
    mi = int(m.group(2))
    s = int(m.group(3))
    ms_str = m.group(4).ljust(3, "0")
    ms = int(ms_str)
    return h * 3600 + mi * 60 + s + ms / 1000.0


def _clean_subtitle_text(raw: str) -> str:
    txt = html.unescape(raw).replace("\r\n", "\n").replace("\r", "\n")
    txt = txt.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    txt = _ASS_TAG_RE.sub("", txt)
    txt = _HTML_TAG_RE.sub("", txt)
    lines = [line.strip() for line in txt.split("\n")]
    return "\n".join(line for line in lines if line)


def parse_srt(content: str) -> list[SubtitleCue]:
    """Parse SubRip (.srt) text into sorted SubtitleCue entries."""
    blocks = re.split(r"\r?\n\s*\r?\n", content.lstrip("\ufeff").strip())
    cues: list[SubtitleCue] = []
    for block in blocks:
        lines = [ln for ln in block.splitlines() if ln.strip() != ""]
        if len(lines) < 2:
            continue
        ts_idx = 1 if "-->" in lines[1] else (0 if "-->" in lines[0] else -1)
        if ts_idx < 0:
            continue
        parts = lines[ts_idx].split("-->")
        if len(parts) != 2:
            continue
        start = _parse_timestamp(parts[0])
        end = _parse_timestamp(parts[1].split()[0] if parts[1].split() else parts[1])
        if start is None or end is None or end <= start:
            continue
        body = _clean_subtitle_text("\n".join(lines[ts_idx + 1:]))
        if body:
            cues.append(SubtitleCue(start=start, end=end, text=body))
    cues.sort(key=lambda c: (c.start, c.end))
    return cues


def parse_vtt(content: str) -> list[SubtitleCue]:
    """Parse WebVTT (.vtt) text into sorted SubtitleCue entries."""
    cleaned = re.sub(r"^WEBVTT[^\n]*\n+", "", content.lstrip("\ufeff"), flags=re.IGNORECASE)
    return parse_srt(cleaned)


def load_sidecar_subtitles(path: str | Path) -> list[SubtitleCue]:
    p = Path(path).resolve(strict=True)
    raw = p.read_text(encoding="utf-8-sig", errors="replace")
    if p.suffix.lower() == ".vtt":
        return parse_vtt(raw)
    return parse_srt(raw)


def _decode_bytes(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def extract_embedded_subtitles(path: str | Path, sub_rel_index: int) -> list[SubtitleCue]:
    """Extract all text subtitle cues from an embedded stream via PyAV."""
    cues: list[SubtitleCue] = []
    with av.open(str(path)) as container:
        subs = list(getattr(container.streams, "subtitles", []) or [])
        if sub_rel_index < 0 or sub_rel_index >= len(subs):
            return cues
        ss = subs[sub_rel_index]
        tb = float(ss.time_base) if ss.time_base else 0.001

        for pkt in container.demux(ss):
            if pkt.pts is None:
                continue
            decoded = ss.decode(pkt)
            if not decoded:
                continue

            pkt_start = float(pkt.pts) * tb
            pkt_dur = float(pkt.duration) * tb if pkt.duration else 2.5

            # Handle both SubtitleSet and list of AssSubtitle/TextSubtitle
            if hasattr(decoded, "rects"):
                pts_us = getattr(decoded, "pts", None)
                base_s = (float(pts_us) / 1_000_000) if pts_us is not None else pkt_start
                sdt = getattr(decoded, "start_display_time", 0) or 0
                edt = getattr(decoded, "end_display_time", 0) or 0
                start = base_s + sdt / 1000.0
                end = base_s + (edt / 1000.0 if edt > sdt else pkt_dur)
                rects = list(decoded.rects)
            else:
                start = pkt_start
                end = pkt_start + max(0.2, pkt_dur)
                rects = list(decoded) if isinstance(decoded, (list, tuple)) else [decoded]

            texts = []
            for r in rects:
                dlg = _decode_bytes(getattr(r, "dialogue", None))
                txt = _decode_bytes(getattr(r, "text", None))
                ass = _decode_bytes(getattr(r, "ass", None))
                raw_text = dlg or txt
                if not raw_text and ass:
                    parts = ass.split(",", 8)
                    raw_text = parts[-1] if parts else ass
                cleaned = _clean_subtitle_text(raw_text)
                if cleaned:
                    texts.append(cleaned)

            merged = "\n".join(texts)
            if merged and end > start:
                cues.append(SubtitleCue(start=start, end=end, text=merged))

    cues.sort(key=lambda c: (c.start, c.end))
    return cues


def cue_at(cues: Sequence[SubtitleCue], t: float) -> str:
    """Return active subtitle text at playback position `t` seconds."""
    if not cues:
        return ""
    starts = [c.start for c in cues]
    idx = bisect.bisect_right(starts, t)
    active: list[str] = []
    # Check cues starting at or before t (scan backwards modestly for overlapping cues)
    scan_from = max(0, idx - 12)
    for c in cues[scan_from:idx]:
        if c.start <= t <= c.end:
            active.append(c.text)
    return "\n".join(active)


# ---------------- Playlist Manager ----------------

@dataclass
class PlaylistItem:
    id: str
    path: str
    title: str
    duration: float
    size_bytes: int
    has_video: bool
    has_audio: bool
    width: int
    height: int
    video_codec: str
    fps: float
    audio_tracks: list[dict[str, Any]] = field(default_factory=list)
    subtitle_tracks: list[dict[str, Any]] = field(default_factory=list)
    sidecar_subtitles: list[dict[str, Any]] = field(default_factory=list)
    thumb_key: str = ""

    @classmethod
    def from_media_info(cls, info: MediaInfo) -> "PlaylistItem":
        return cls(
            id=uuid.uuid4().hex[:12],
            path=info.path,
            title=info.title,
            duration=info.duration,
            size_bytes=info.size_bytes,
            has_video=info.has_video,
            has_audio=info.has_audio,
            width=info.width,
            height=info.height,
            video_codec=info.video_codec,
            fps=info.fps,
            audio_tracks=list(info.audio_tracks),
            subtitle_tracks=list(info.subtitle_tracks),
            sidecar_subtitles=list(info.sidecar_subtitles),
            thumb_key=info.thumb_key,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PlaylistManager:
    """Manages ordered playlist items, current track, loop modes (off/one/all), and shuffle."""

    def __init__(
        self,
        loop_mode: str = "off",
        shuffle: bool = False,
        rng: Optional[random.Random] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.items: list[PlaylistItem] = []
        self.current_id: Optional[str] = None
        self.loop_mode: str = loop_mode if loop_mode in VALID_LOOP_MODES else "off"
        self.shuffle: bool = bool(shuffle)
        self._played_ids: set[str] = set()
        self._history: list[str] = []
        self._rng = rng or random.Random()

    def current_item(self) -> Optional[PlaylistItem]:
        with self._lock:
            for item in self.items:
                if item.id == self.current_id:
                    return item
            return None

    def current_index(self) -> int:
        with self._lock:
            for i, item in enumerate(self.items):
                if item.id == self.current_id:
                    return i
            return -1

    def add(
        self,
        item: PlaylistItem,
        *,
        play_next: bool = False,
        at_index: Optional[int] = None,
    ) -> PlaylistItem:
        with self._lock:
            if play_next:
                cur_idx = self.current_index()
                insert_at = (cur_idx + 1) if cur_idx >= 0 else 0
                self.items.insert(insert_at, item)
            elif at_index is not None:
                idx = max(0, min(at_index, len(self.items)))
                self.items.insert(idx, item)
            else:
                self.items.append(item)
            return item

    def remove(self, item_id: str) -> tuple[Optional[PlaylistItem], bool]:
        with self._lock:
            idx = next((i for i, x in enumerate(self.items) if x.id == item_id), -1)
            if idx < 0:
                return None, False
            removed = self.items.pop(idx)
            was_current = self.current_id == item_id
            self._played_ids.discard(item_id)
            self._history = [hid for hid in self._history if hid != item_id]
            if was_current:
                self.current_id = None
            return removed, was_current

    def reorder(self, ordered_ids: Sequence[str]) -> bool:
        """Reorder items to match ordered_ids (preserving any unlisted items at the end)."""
        with self._lock:
            by_id = {x.id: x for x in self.items}
            seen: set[str] = set()
            new_list: list[PlaylistItem] = []
            for item_id in ordered_ids:
                if item_id in by_id and item_id not in seen:
                    new_list.append(by_id[item_id])
                    seen.add(item_id)
            for item in self.items:
                if item.id not in seen:
                    new_list.append(item)
            self.items = new_list
            return True

    def move(self, from_index: int, to_index: int) -> bool:
        with self._lock:
            n = len(self.items)
            if not (0 <= from_index < n) or not (0 <= to_index < n):
                return False
            item = self.items.pop(from_index)
            self.items.insert(to_index, item)
            return True

    def play(self, item_id: str) -> Optional[PlaylistItem]:
        with self._lock:
            item = next((x for x in self.items if x.id == item_id), None)
            if item is None:
                return None
            if self.current_id and self.current_id != item_id:
                self._history.append(self.current_id)
            self.current_id = item.id
            self._played_ids.add(item.id)
            return item

    def clear(self) -> None:
        with self._lock:
            self.items.clear()
            self.current_id = None
            self._played_ids.clear()
            self._history.clear()

    def set_loop_mode(self, mode: str) -> str:
        with self._lock:
            if mode not in VALID_LOOP_MODES:
                raise ValueError(f"Invalid loop mode: {mode}")
            self.loop_mode = mode
            return self.loop_mode

    def set_shuffle(self, enabled: bool) -> bool:
        with self._lock:
            self.shuffle = bool(enabled)
            self._played_ids = {self.current_id} if self.current_id else set()
            return self.shuffle

    def next(self, *, auto: bool = False) -> Optional[PlaylistItem]:
        """Advance to the next item according to loop_mode and shuffle."""
        with self._lock:
            if not self.items:
                self.current_id = None
                return None

            cur = self.current_item()
            if auto and self.loop_mode == "one" and cur is not None:
                return cur

            if self.shuffle:
                if cur is not None:
                    self._played_ids.add(cur.id)
                candidates = [
                    x for x in self.items
                    if x.id not in self._played_ids and x.id != self.current_id
                ]
                if not candidates:
                    if self.loop_mode == "all":
                        self._played_ids.clear()
                        candidates = [x for x in self.items if x.id != self.current_id] or list(self.items)
                    else:
                        return None
                chosen = self._rng.choice(candidates)
                if cur is not None and cur.id != chosen.id:
                    self._history.append(cur.id)
                self.current_id = chosen.id
                self._played_ids.add(chosen.id)
                return chosen

            idx = self.current_index()
            if idx < 0:
                chosen = self.items[0]
            elif idx + 1 < len(self.items):
                chosen = self.items[idx + 1]
            elif self.loop_mode == "all":
                chosen = self.items[0]
            else:
                return None

            if cur is not None and cur.id != chosen.id:
                self._history.append(cur.id)
            self.current_id = chosen.id
            self._played_ids.add(chosen.id)
            return chosen

    def prev(self) -> Optional[PlaylistItem]:
        """Go back to previous track via history (if shuffle) or sequential order."""
        with self._lock:
            if not self.items:
                return None
            if self.shuffle and self._history:
                prev_id = self._history.pop()
                target = next((x for x in self.items if x.id == prev_id), None)
                if target is not None:
                    self.current_id = target.id
                    return target

            idx = self.current_index()
            if idx < 0:
                chosen = self.items[0]
            elif idx - 1 >= 0:
                chosen = self.items[idx - 1]
            elif self.loop_mode == "all":
                chosen = self.items[-1]
            else:
                chosen = self.items[0]
            self.current_id = chosen.id
            return chosen

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "items": [x.to_dict() for x in self.items],
                "current_id": self.current_id,
                "current_index": self.current_index(),
                "loop_mode": self.loop_mode,
                "shuffle": self.shuffle,
            }


# ---------------- Library & Recent Files ----------------

class LibraryManager:
    """Manages indexed library folders, thumbnail cache, and recent files list."""

    def __init__(self, data_dir: Path, max_recent: int = 25) -> None:
        self.data_dir = data_dir
        self.thumb_dir = data_dir / "thumbs"
        self.thumb_dir.mkdir(parents=True, exist_ok=True)
        self.library_path = data_dir / "library.json"
        self.recent_path = data_dir / "recent.json"
        self.max_recent = max_recent
        self._lock = threading.RLock()
        self.items: dict[str, dict[str, Any]] = {}
        self.recent: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if self.library_path.exists():
            try:
                raw = json.loads(self.library_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self.items = raw
            except Exception:
                self.items = {}
        if self.recent_path.exists():
            try:
                raw = json.loads(self.recent_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    self.recent = raw[: self.max_recent]
            except Exception:
                self.recent = []

    def _save_library(self) -> None:
        atomic_write_json(self.library_path, self.items)

    def _save_recent(self) -> None:
        atomic_write_json(self.recent_path, self.recent)

    def record_recent(self, info: MediaInfo) -> None:
        with self._lock:
            entry = {
                "path": info.path,
                "title": info.title,
                "duration": info.duration,
                "width": info.width,
                "height": info.height,
                "video_codec": info.video_codec,
                "size_bytes": info.size_bytes,
                "thumb_key": info.thumb_key,
                "last_opened": time.time(),
            }
            self.recent = [r for r in self.recent if r.get("path") != info.path]
            self.recent.insert(0, entry)
            self.recent = self.recent[: self.max_recent]
            self._save_recent()

    def scan_folder(self, folder_path: str | Path) -> list[dict[str, Any]]:
        """Scan a folder recursively for media files, probe metadata, and cache thumbnails."""
        folder = Path(folder_path).resolve(strict=True)
        if not folder.is_dir():
            raise PathValidationError(f"Not a directory: {folder}")

        found: list[dict[str, Any]] = []
        for root_str, _, files in os.walk(folder):
            for fname in sorted(files):
                p = Path(root_str) / fname
                if p.suffix.lower() not in ALLOWED_MEDIA_EXTS:
                    continue
                try:
                    info = probe_media(p)
                    get_or_create_thumbnail(p, self.thumb_dir, thumb_key=info.thumb_key)
                    d = info.to_dict()
                    d["folder"] = str(folder)
                    found.append(d)
                except Exception as exc:
                    logger.debug("Skipping unreadable file %s: %s", p, exc)

        with self._lock:
            # Replace entries belonging to this folder
            prefix = str(folder).lower()
            self.items = {
                k: v for k, v in self.items.items()
                if str(v.get("folder", "")).lower() != prefix
            }
            for entry in found:
                self.items[entry["path"]] = entry
            self._save_library()
        return found

    def remove_folder(self, folder_path: str | Path) -> None:
        target = str(Path(folder_path).resolve(strict=False)).lower()
        with self._lock:
            self.items = {
                k: v for k, v in self.items.items()
                if str(v.get("folder", "")).lower() != target
            }
            self._save_library()

    def get_library_list(self) -> list[dict[str, Any]]:
        with self._lock:
            items = [dict(v) for v in self.items.values()]
            items.sort(key=lambda x: str(x.get("title", "")).lower())
            return items

    def get_recent_list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.recent]

    def prune_missing(self) -> int:
        """Remove entries whose underlying file no longer exists."""
        removed = 0
        with self._lock:
            before_lib = len(self.items)
            self.items = {k: v for k, v in self.items.items() if Path(v["path"]).exists()}
            removed += before_lib - len(self.items)
            before_rec = len(self.recent)
            self.recent = [r for r in self.recent if Path(r["path"]).exists()]
            removed += before_rec - len(self.recent)
            if before_lib != len(self.items):
                self._save_library()
            if before_rec != len(self.recent):
                self._save_recent()
        return removed

    def prune_old_thumbs(self, max_age_days: int = 30) -> int:
        """Delete cached thumbnails older than `max_age_days` that are not referenced."""
        if not self.thumb_dir.exists():
            return 0
        with self._lock:
            active_keys = {
                str(v.get("thumb_key", ""))
                for v in list(self.items.values()) + list(self.recent)
                if v.get("thumb_key")
            }
        cutoff = time.time() - max(1, int(max_age_days)) * 86400
        deleted = 0
        for p in self.thumb_dir.glob("*.jpg"):
            if p.stem in active_keys:
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    deleted += 1
            except OSError:
                pass
        return deleted

    def find_thumb_by_key(self, thumb_key: str) -> Optional[Path]:
        if not re.fullmatch(r"[a-f0-9]{16,64}", thumb_key or ""):
            return None
        p = self.thumb_dir / f"{thumb_key}.jpg"
        return p if p.exists() else None
