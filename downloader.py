"""URL video & audio downloader powered by yt-dlp and bundled PyAV (no external ffmpeg.exe)."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import av
import yt_dlp

from config import APP_NAME
from media import sanitize_filename

logger = logging.getLogger(APP_NAME + ".downloader")

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_MEDIA_EXTS = {
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".flv", ".3gp",
    ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac",
}
_AUDIO_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac"}
_MANIFEST_EXTS = {".m3u8", ".mpd"}

_MIME_TO_EXT = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/quicktime": ".mov",
    "video/x-msvideo": ".avi",
    "video/mp2t": ".ts",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
}


class DownloadValidationError(ValueError):
    """Raised when a download URL or format selection is invalid or blocked."""


class DownloadCancelled(RuntimeError):
    """Raised internally inside yt-dlp progress hook when user cancels a job."""


def validate_download_url(raw_url: str) -> str:
    """Allow http/https URLs while blocking loopback, unspecified, and link-local SSRF targets."""
    raw = str(raw_url or "").strip()
    if not raw:
        raise DownloadValidationError("Please enter a video URL.")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise DownloadValidationError("Only http:// and https:// URLs are supported.")
    if parsed.username or parsed.password:
        raise DownloadValidationError("URLs containing embedded credentials are not allowed.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise DownloadValidationError("Invalid URL hostname.")
    if host in ("localhost", "localhost.localdomain", "0.0.0.0", "::", "::1"):
        raise DownloadValidationError("Localhost download URLs are blocked.")
    ip = None
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is not None and (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast):
        raise DownloadValidationError("Loopback or link-local IP download URLs are blocked.")
    return urllib.parse.urlunparse(parsed)


def _fmt_size(num_bytes: Optional[float]) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    n = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit in ("MB", "GB") else f"{round(n)} {unit}"
        n /= 1024
    return ""


def _height_label(h: int) -> str:
    if h >= 2160:
        return f"{h}p (4K)"
    if h >= 1440:
        return f"{h}p (2K)"
    if h >= 1080:
        return f"{h}p (Full HD)"
    if h >= 720:
        return f"{h}p (HD)"
    return f"{h}p"


def _detected_js_runtimes() -> dict[str, dict[str, str]]:
    runtimes: dict[str, dict[str, str]] = {}
    for name in ("deno", "node", "bun"):
        found = shutil.which(name)
        if found:
            runtimes[name] = {"path": found}
    return runtimes


def _base_ydl_opts(extra: Optional[dict[str, Any]] = None, referer: str = "") -> dict[str, Any]:
    headers = {"User-Agent": _BROWSER_UA}
    if referer:
        headers["Referer"] = referer
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 3,
        "http_headers": headers,
    }
    js_rt = _detected_js_runtimes()
    if js_rt:
        opts["js_runtimes"] = js_rt
    if extra:
        opts.update(extra)
    return opts


def _extract_filename_from_cd(cd: str) -> str:
    if not cd:
        return ""
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.IGNORECASE)
    if m:
        return urllib.parse.unquote(m.group(1)).strip().strip('"')
    m = re.search(r'filename="?([^";]+)"?', cd, re.IGNORECASE)
    if m:
        return m.group(1).strip().strip('"')
    return ""


def _guess_ext(url: str, content_type: str = "", filename: str = "") -> str:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in _MIME_TO_EXT:
        return _MIME_TO_EXT[ct]
    for candidate in (filename, urllib.parse.urlparse(url).path):
        ext = Path(candidate).suffix.lower()
        if ext in _MEDIA_EXTS or ext in _MANIFEST_EXTS:
            return ext
    guessed = mimetypes.guess_extension(ct) if ct else None
    if guessed and guessed.lower() in _MEDIA_EXTS:
        return guessed.lower()
    return ".mp4"


def _title_from_url_or_cd(url: str, cd: str = "") -> str:
    fname = _extract_filename_from_cd(cd)
    if fname:
        stem = Path(fname).stem
        if stem:
            return stem
    path_name = urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name or "")
    stem = Path(path_name).stem
    if stem and stem not in ("watch", "video", "stream", "play", "index", "download"):
        return stem
    host = (urllib.parse.urlparse(url).hostname or "").removeprefix("www.")
    return f"Media from {host}" if host else "Downloaded Media"


def _extract_html_media_candidates(page_html: str, base_url: str) -> tuple[str, str, list[str]]:
    """Extract (title, thumbnail, candidate_media_urls) from an arbitrary HTML page."""
    title = ""
    thumb = ""

    m_og_title = re.search(
        r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    )
    if m_og_title:
        title = html.unescape(m_og_title.group(1)).strip()
    if not title:
        m_title = re.search(r"<title[^>]*>(.*?)</title>", page_html, re.IGNORECASE | re.DOTALL)
        if m_title:
            title = re.sub(r"\s+", " ", html.unescape(m_title.group(1))).strip()

    m_thumb = re.search(
        r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\']([^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    )
    if m_thumb:
        thumb = urllib.parse.urljoin(base_url, html.unescape(m_thumb.group(1)).strip())

    raw_candidates: list[str] = []

    # 1. OpenGraph / Twitter media meta tags
    for pat in (
        r'<meta[^>]+(?:property|name)=["\'](?:og:video(?::secure_url|:url)?|twitter:player:stream|og:audio(?::secure_url|:url)?)["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:video(?::secure_url|:url)?|twitter:player:stream|og:audio(?::secure_url|:url)?)["\']',
    ):
        raw_candidates.extend(re.findall(pat, page_html, re.IGNORECASE))

    # 2. HTML5 <video>, <audio>, <source> tags (src or data-src)
    for tag_pat in (
        r'<(?:video|audio|source)\b[^>]+(?:src|data-src)=["\']([^"\']+)["\']',
    ):
        raw_candidates.extend(re.findall(tag_pat, page_html, re.IGNORECASE))

    # 3. JSON-LD / inline JS contentUrl or file
    raw_candidates.extend(
        re.findall(r'["\'](?:contentUrl|embedUrl|file)["\']\s*:\s*["\']([^"\']+)["\']', page_html, re.IGNORECASE)
    )

    # 4. Direct media/manifest URLs anywhere in HTML/JS
    raw_candidates.extend(
        re.findall(
            r'((?:https?:)?//[^\s"\'<>\\]+\.(?:m3u8|mpd|mp4|webm|mov|m4v|mp3|m4a|ogg|opus|wav|flac)(?:\?[^\s"\'<>\\]*)?)',
            page_html,
            re.IGNORECASE,
        )
    )

    seen: set[str] = set()
    urls: list[str] = []
    for raw in raw_candidates:
        u = html.unescape(raw).replace("\\/", "/").strip()
        if not u or u.startswith(("data:", "blob:", "javascript:")):
            continue
        abs_u = urllib.parse.urljoin(base_url, u)
        try:
            validated = validate_download_url(abs_u)
        except DownloadValidationError:
            continue
        if validated not in seen:
            seen.add(validated)
            urls.append(validated)
    return title, thumb, urls


def _discover_direct_or_html_media(raw_url: str, timeout: int = 20) -> dict[str, Any]:
    """Inspect an arbitrary HTTP(S) URL for direct media, HLS/DASH, or embedded HTML media."""
    url = validate_download_url(raw_url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _BROWSER_UA,
            "Accept": "*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = validate_download_url(resp.geturl() or url)
        ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        cd = resp.headers.get("Content-Disposition") or ""
        cl_raw = resp.headers.get("Content-Length") or "0"
        try:
            content_length = int(cl_raw)
        except ValueError:
            content_length = 0

        path_ext = Path(urllib.parse.urlparse(final_url).path).suffix.lower()
        is_manifest = (
            ct in ("application/vnd.apple.mpegurl", "application/x-mpegurl", "application/dash+xml")
            or path_ext in _MANIFEST_EXTS
        )
        if is_manifest:
            return {
                "kind": "manifest",
                "media_url": final_url,
                "referer": url,
                "title": _title_from_url_or_cd(final_url, cd),
                "thumbnail": "",
                "content_type": ct,
                "content_length": content_length,
                "ext": path_ext or ".mp4",
            }

        is_direct_media = (
            ct.startswith("video/")
            or ct.startswith("audio/")
            or (ct == "application/octet-stream" and (path_ext in _MEDIA_EXTS or bool(_extract_filename_from_cd(cd))))
            or (not ct and path_ext in _MEDIA_EXTS)
        )
        if is_direct_media:
            ext = _guess_ext(final_url, ct, _extract_filename_from_cd(cd))
            return {
                "kind": "direct",
                "media_url": final_url,
                "referer": url,
                "title": _title_from_url_or_cd(final_url, cd),
                "thumbnail": "",
                "content_type": ct,
                "content_length": content_length,
                "ext": ext,
            }

        if "html" in ct or ct in ("", "text/plain", "application/xhtml+xml"):
            raw_bytes = resp.read(2 * 1024 * 1024)
            text = raw_bytes.decode("utf-8", errors="replace")
            page_title, thumb, candidates = _extract_html_media_candidates(text, final_url)
            if not candidates:
                raise RuntimeError("No downloadable video or audio stream found at this URL.")
            best = candidates[0]
            best_ext = Path(urllib.parse.urlparse(best).path).suffix.lower()
            return {
                "kind": "manifest" if best_ext in _MANIFEST_EXTS else "discovered",
                "media_url": best,
                "candidates": candidates,
                "referer": final_url,
                "title": page_title or _title_from_url_or_cd(best),
                "thumbnail": thumb,
                "content_type": "",
                "content_length": 0,
                "ext": best_ext if best_ext in _MEDIA_EXTS else ".mp4",
            }

    raise RuntimeError(f"URL returned non-media content ({ct or 'unknown'}).")


def _probe_result_dict(
    *,
    url: str,
    title: str,
    duration: float = 0.0,
    uploader: str = "",
    thumbnail: str = "",
    extractor: str = "Web",
    video_qualities: Optional[list[dict[str, Any]]] = None,
    best_abr: float = 0.0,
) -> dict[str, Any]:
    vq = video_qualities or [
        {"id": "video_best", "height": 0, "label": "Best Available Quality", "size_text": ""}
    ]
    abr_str = f" (~{int(round(best_abr))} kbps)" if best_abr else ""
    audio_qualities = [
        {"id": "audio_mp3_320", "label": "MP3 Audio — Best (320 kbps)", "ext": "mp3"},
        {"id": "audio_mp3_192", "label": "MP3 Audio — Standard (192 kbps)", "ext": "mp3"},
        {"id": "audio_m4a", "label": f"M4A / AAC Audio{abr_str}", "ext": "m4a"},
        {"id": "audio_best", "label": f"Original Audio{abr_str}", "ext": "original"},
    ]
    return {
        "url": url,
        "title": title or "Downloaded Media",
        "duration": duration,
        "uploader": uploader,
        "thumbnail": thumbnail,
        "extractor": extractor,
        "video_qualities": vq,
        "audio_qualities": audio_qualities,
    }


def _build_probe_from_ydl_info(url: str, info: dict[str, Any]) -> dict[str, Any]:
    if "entries" in info and info.get("entries"):
        first = next((e for e in info["entries"] if e), None)
        if isinstance(first, dict):
            info = first

    formats = list(info.get("formats") or [])
    best_audio_bytes = 0
    best_abr = 0.0
    for f in formats:
        ac = f.get("acodec")
        vc = f.get("vcodec")
        if ac and ac != "none" and (not vc or vc == "none"):
            sz = f.get("filesize") or f.get("filesize_approx") or 0
            abr = float(f.get("abr") or 0)
            if abr >= best_abr:
                best_abr = abr
                best_audio_bytes = int(sz or 0)

    by_height: dict[int, dict[str, Any]] = {}
    for f in formats:
        vc = f.get("vcodec")
        h = int(f.get("height") or 0)
        if not vc or vc == "none" or h < 144:
            continue
        has_audio = bool(f.get("acodec") and f.get("acodec") != "none")
        sz = int(f.get("filesize") or f.get("filesize_approx") or 0)
        est_sz = sz if (has_audio or sz == 0) else (sz + best_audio_bytes)
        fps = int(round(float(f.get("fps") or 0)))
        ext = str(f.get("ext") or "mp4").lower()
        prev = by_height.get(h)
        score = (1 if ext == "mp4" else 0, 1 if has_audio else 0, fps, est_sz)
        if prev is None or score > prev["_score"]:
            by_height[h] = {
                "id": f"video_{h}",
                "height": h,
                "label": _height_label(h) + (f" {fps}fps" if fps >= 48 else ""),
                "size_text": _fmt_size(est_sz),
                "_score": score,
            }

    video_qualities: list[dict[str, Any]] = [
        {"id": "video_best", "height": 0, "label": "Best Available Quality", "size_text": ""}
    ]
    for h in sorted(by_height.keys(), reverse=True):
        entry = by_height[h]
        video_qualities.append({
            "id": entry["id"],
            "height": entry["height"],
            "label": entry["label"],
            "size_text": entry["size_text"],
        })

    return _probe_result_dict(
        url=url,
        title=str(info.get("title") or "Downloaded Video"),
        duration=float(info.get("duration") or 0.0),
        uploader=str(info.get("uploader") or info.get("channel") or ""),
        thumbnail=str(info.get("thumbnail") or ""),
        extractor=str(info.get("extractor_key") or info.get("extractor") or "Web"),
        video_qualities=video_qualities,
        best_abr=best_abr,
    )


def probe_url_formats(raw_url: str) -> dict[str, Any]:
    """Extract metadata and selectable Video+Audio / Audio-Only quality presets for any URL."""
    url = validate_download_url(raw_url)
    ydl_opts = _base_ydl_opts({"skip_download": True, "socket_timeout": 15})
    ydl_exc: Optional[Exception] = None
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if isinstance(info, dict):
            return _build_probe_from_ydl_info(url, info)
    except Exception as exc:
        ydl_exc = exc

    # Fallback: direct media URL, HLS/DASH manifest, or HTML page with embedded video/audio
    try:
        found = _discover_direct_or_html_media(url)
    except Exception as fb_exc:
        raise RuntimeError(f"Could not inspect URL: {ydl_exc or fb_exc}") from fb_exc

    media_url = found["media_url"]
    referer = found.get("referer", url)
    if found["kind"] in ("manifest", "discovered"):
        try:
            with yt_dlp.YoutubeDL(_base_ydl_opts({"skip_download": True, "socket_timeout": 15}, referer=referer)) as ydl:
                info = ydl.extract_info(media_url, download=False)
            if isinstance(info, dict):
                res = _build_probe_from_ydl_info(media_url, info)
                if found.get("title") and res["title"] in ("Downloaded Video", "Downloaded Media"):
                    res["title"] = found["title"]
                if found.get("thumbnail") and not res["thumbnail"]:
                    res["thumbnail"] = found["thumbnail"]
                return res
        except Exception:
            pass

    size_txt = _fmt_size(found.get("content_length"))
    return _probe_result_dict(
        url=media_url,
        title=found.get("title") or "Downloaded Media",
        thumbnail=found.get("thumbnail") or "",
        extractor="Direct URL" if found["kind"] == "direct" else "Web Page",
        video_qualities=[
            {"id": "video_best", "height": 0, "label": "Best Available Quality", "size_text": size_txt}
        ],
    )


def pyav_mux_av(video_path: Path, audio_path: Path, out_path: Path) -> Path:
    """Losslessly remux separate video and audio files into one container using PyAV."""
    in_v = av.open(str(video_path))
    in_a = av.open(str(audio_path))
    out_c = None
    try:
        v_streams = list(in_v.streams.video)
        a_streams = list(in_a.streams.audio)
        if not v_streams or not a_streams:
            raise RuntimeError("Missing video or audio stream for muxing")

        in_vs = v_streams[0]
        in_as = a_streams[0]
        out_c = av.open(str(out_path), mode="w")
        try:
            out_vs = out_c.add_stream_from_template(in_vs, opaque=True)
        except Exception:
            out_vs = out_c.add_stream_from_template(in_vs)
        try:
            out_as = out_c.add_stream_from_template(in_as, opaque=True)
        except Exception:
            out_as = out_c.add_stream_from_template(in_as)

        last_v_dts: Optional[int] = None
        for pkt in in_v.demux(in_vs):
            if pkt.dts is None:
                continue
            if last_v_dts is not None and pkt.dts <= last_v_dts:
                pkt.dts = last_v_dts + 1
                if pkt.pts is not None and pkt.pts < pkt.dts:
                    pkt.pts = pkt.dts
            last_v_dts = pkt.dts
            pkt.stream = out_vs
            out_c.mux(pkt)

        last_a_dts: Optional[int] = None
        for pkt in in_a.demux(in_as):
            if pkt.dts is None:
                continue
            if last_a_dts is not None and pkt.dts <= last_a_dts:
                pkt.dts = last_a_dts + 1
                if pkt.pts is not None and pkt.pts < pkt.dts:
                    pkt.pts = pkt.dts
            last_a_dts = pkt.dts
            pkt.stream = out_as
            out_c.mux(pkt)
        return out_path
    finally:
        if out_c is not None:
            try:
                out_c.close()
            except Exception:
                pass
        in_v.close()
        in_a.close()


def pyav_extract_audio(
    src_path: Path,
    out_path: Path,
    codec_name: str = "libmp3lame",
    bitrate: int = 192_000,
) -> Path:
    """Extract/transcode audio from any media file into .mp3 or .m4a using PyAV."""
    in_c = av.open(str(src_path))
    out_c = None
    try:
        a_streams = list(in_c.streams.audio)
        if not a_streams:
            raise RuntimeError("Source media has no audio stream")
        in_as = a_streams[0]
        out_c = av.open(str(out_path), mode="w")
        out_as = out_c.add_stream(codec_name, rate=48000)
        out_as.bit_rate = int(bitrate)
        if hasattr(out_as, "layout"):
            out_as.layout = "stereo"
        fmt_name = getattr(getattr(out_as, "format", None), "name", None) or "fltp"
        resampler = av.AudioResampler(format=fmt_name, layout="stereo", rate=48000)
        frame_size = getattr(out_as.codec_context, "frame_size", 0) or 1152
        fifo = av.AudioFifo()
        pts = 0

        for frame in in_c.decode(in_as):
            res = resampler.resample(frame)
            if res is None:
                res = []
            elif not isinstance(res, list):
                res = [res]
            for r in res:
                r.pts = None
                fifo.write(r)
            while True:
                chunk = fifo.read(frame_size)
                if chunk is None:
                    break
                chunk.pts = pts
                pts += chunk.samples
                for pkt in out_as.encode(chunk):
                    out_c.mux(pkt)

        # Drain remaining samples in FIFO
        rem = fifo.read()
        if rem is not None:
            rem.pts = pts
            for pkt in out_as.encode(rem):
                out_c.mux(pkt)
        for pkt in out_as.encode(None):
            out_c.mux(pkt)
        return out_path
    finally:
        if out_c is not None:
            try:
                out_c.close()
            except Exception:
                pass
        in_c.close()


def _unique_dest_path(target_dir: Path, base_title: str, ext: str) -> Path:
    ext = ext if ext.startswith(".") else f".{ext}"
    clean_name = sanitize_filename(f"{base_title or 'download'}{ext}")
    stem = Path(clean_name).stem or "download"
    cand = target_dir / f"{stem}{ext}"
    idx = 2
    while cand.exists():
        cand = target_dir / f"{stem} ({idx}){ext}"
        idx += 1
    return cand


@dataclass
class DownloadJob:
    id: str
    url: str
    mode: str  # "video" | "audio"
    quality: str
    target_dir: str
    title: str = "Preparing…"
    status: str = "queued"  # queued | downloading | processing | done | error | cancelled
    percent: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    eta_sec: Optional[float] = None
    output_path: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "mode": self.mode,
            "quality": self.quality,
            "target_dir": self.target_dir,
            "title": self.title,
            "status": self.status,
            "percent": self.percent,
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "speed_bps": self.speed_bps,
            "eta_sec": self.eta_sec,
            "output_path": self.output_path,
            "error": self.error,
            "created_at": self.created_at,
        }


class DownloadManager:
    """Manages concurrent URL video/audio downloads with live progress and cancellation."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        on_progress: Optional[Callable[[dict[str, Any]], Any]] = None,
        on_complete: Optional[Callable[[DownloadJob], Any]] = None,
    ) -> None:
        self.loop = loop
        self._on_progress = on_progress
        self._on_complete = on_complete
        self._lock = threading.Lock()
        self._jobs: dict[str, DownloadJob] = {}
        self._order: list[str] = []

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._jobs[jid].to_dict() for jid in reversed(self._order[-15:]) if jid in self._jobs]

    def start_download(
        self,
        *,
        url: str,
        mode: str,
        quality: str,
        target_dir: Path,
        title: str = "",
    ) -> DownloadJob:
        clean_url = validate_download_url(url)
        clean_mode = "audio" if str(mode).lower() == "audio" else "video"
        target_dir.mkdir(parents=True, exist_ok=True)
        jid = secrets.token_hex(6)
        job = DownloadJob(
            id=jid,
            url=clean_url,
            mode=clean_mode,
            quality=str(quality or ("audio_mp3_192" if clean_mode == "audio" else "video_best")),
            target_dir=str(target_dir),
            title=str(title or "Fetching media info…"),
            status="downloading",
        )
        with self._lock:
            self._jobs[jid] = job
            self._order.append(jid)
        self._emit_progress(job)
        t = threading.Thread(
            target=self._run_job,
            args=(job,),
            name=f"Download-{jid}",
            daemon=True,
        )
        t.start()
        return job

    def cancel_job(self, job_id: str) -> Optional[DownloadJob]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        job.cancel_event.set()
        if job.status in ("queued", "downloading"):
            job.status = "cancelled"
            self._emit_progress(job)
        return job

    def _emit_progress(self, job: DownloadJob) -> None:
        if self._on_progress is None:
            return
        payload = job.to_dict()
        try:
            self.loop.call_soon_threadsafe(lambda: self.loop.create_task(self._on_progress(payload)))
        except RuntimeError:
            pass

    def _run_job(self, job: DownloadJob) -> None:
        last_push = 0.0
        target_dir = Path(job.target_dir)

        def _hook(d: dict[str, Any]) -> None:
            nonlocal last_push
            if job.cancel_event.is_set():
                raise DownloadCancelled("Cancelled by user")
            st = d.get("status")
            if st == "downloading":
                job.status = "downloading"
                dl = int(d.get("downloaded_bytes") or 0)
                tot = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
                job.downloaded_bytes = dl
                job.total_bytes = tot
                if tot > 0:
                    job.percent = min(99.0, round((dl / tot) * 100.0, 1))
                job.speed_bps = float(d.get("speed") or 0.0)
                job.eta_sec = float(d["eta"]) if d.get("eta") is not None else None
                now = time.monotonic()
                if now - last_push >= 0.25:
                    last_push = now
                    self._emit_progress(job)

        with tempfile.TemporaryDirectory(prefix="wt_dl_") as td_str:
            td = Path(td_str)
            try:
                if job.mode == "audio":
                    self._download_audio(job, td, target_dir, _hook)
                else:
                    self._download_video(job, td, target_dir, _hook)

                if job.cancel_event.is_set():
                    job.status = "cancelled"
                    self._emit_progress(job)
                    return

                job.status = "done"
                job.percent = 100.0
                job.eta_sec = 0.0
                self._emit_progress(job)
                if self._on_complete is not None:
                    try:
                        self.loop.call_soon_threadsafe(
                            lambda: self.loop.create_task(self._on_complete(job))
                        )
                    except RuntimeError:
                        pass
            except DownloadCancelled:
                job.status = "cancelled"
                job.error = ""
                self._emit_progress(job)
            except Exception as exc:
                logger.warning("Download %s failed: %s", job.id, exc)
                job.status = "error"
                job.error = str(exc)
                self._emit_progress(job)

    def _download_direct_http(
        self,
        media_url: str,
        td: Path,
        job: DownloadJob,
        *,
        referer: str = "",
        default_ext: str = ".mp4",
    ) -> Path:
        headers = {"User-Agent": _BROWSER_UA, "Accept": "*/*"}
        if referer:
            headers["Referer"] = referer
        req = urllib.request.Request(media_url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            final_url = validate_download_url(resp.geturl() or media_url)
            ct = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            cd = resp.headers.get("Content-Disposition") or ""
            ext = _guess_ext(final_url, ct, _extract_filename_from_cd(cd)) or default_ext
            if job.title in ("Preparing…", "Fetching media info…", ""):
                job.title = _title_from_url_or_cd(final_url, cd)
            cl_raw = resp.headers.get("Content-Length") or "0"
            try:
                total = int(cl_raw)
            except ValueError:
                total = 0
            job.total_bytes = total
            job.status = "downloading"
            self._emit_progress(job)

            out_file = td / f"direct_media{ext}"
            downloaded = 0
            start_ts = time.monotonic()
            last_push = 0.0
            with open(out_file, "wb") as fh:
                while True:
                    if job.cancel_event.is_set():
                        raise DownloadCancelled("Cancelled by user")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    fh.write(chunk)
                    downloaded += len(chunk)
                    job.downloaded_bytes = downloaded
                    if total > 0:
                        job.percent = min(99.0, round((downloaded / total) * 100.0, 1))
                    elapsed = max(0.05, time.monotonic() - start_ts)
                    speed = downloaded / elapsed
                    job.speed_bps = speed
                    if total > 0 and speed > 0:
                        job.eta_sec = max(0.0, (total - downloaded) / speed)
                    now = time.monotonic()
                    if now - last_push >= 0.25:
                        last_push = now
                        self._emit_progress(job)
        return out_file

    def _download_video(
        self,
        job: DownloadJob,
        td: Path,
        target_dir: Path,
        hook: Callable[[dict[str, Any]], None],
    ) -> None:
        height = 0
        if job.quality.startswith("video_") and job.quality != "video_best":
            try:
                height = int(job.quality.split("_", 1)[1])
            except ValueError:
                height = 0

        h_filter = f"[height<={height}]" if height > 0 else ""
        target_url = job.url
        referer = ""
        info: Optional[dict[str, Any]] = None

        try:
            with yt_dlp.YoutubeDL(_base_ydl_opts({"skip_download": True})) as ydl:
                extracted = ydl.extract_info(target_url, download=False)
                if isinstance(extracted, dict) and extracted.get("entries"):
                    extracted = next((e for e in extracted["entries"] if e), extracted)
                if isinstance(extracted, dict):
                    info = extracted
        except Exception:
            info = None

        if info is None:
            found = _discover_direct_or_html_media(job.url)
            target_url = found["media_url"]
            referer = found.get("referer", job.url)
            if found.get("title"):
                job.title = str(found["title"])
                self._emit_progress(job)

            if found["kind"] == "direct":
                src = self._download_direct_http(
                    target_url, td, job, referer=referer, default_ext=found.get("ext", ".mp4")
                )
                dest = _unique_dest_path(target_dir, job.title, src.suffix or ".mp4")
                shutil.move(str(src), str(dest))
                job.output_path = str(dest)
                return

            try:
                with yt_dlp.YoutubeDL(_base_ydl_opts({"skip_download": True}, referer=referer)) as ydl:
                    extracted = ydl.extract_info(target_url, download=False)
                    if isinstance(extracted, dict) and extracted.get("entries"):
                        extracted = next((e for e in extracted["entries"] if e), extracted)
                    if isinstance(extracted, dict):
                        info = extracted
            except Exception:
                src = self._download_direct_http(
                    target_url, td, job, referer=referer, default_ext=found.get("ext", ".mp4")
                )
                dest = _unique_dest_path(target_dir, job.title, src.suffix or ".mp4")
                shutil.move(str(src), str(dest))
                job.output_path = str(dest)
                return

        if isinstance(info, dict) and info.get("title"):
            job.title = str(info["title"])
            self._emit_progress(job)

        formats = list((info or {}).get("formats") or [])
        has_adaptive = any(
            f.get("vcodec") not in (None, "none") and f.get("acodec") in (None, "none")
            for f in formats
        ) and any(
            f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
            for f in formats
        )
        has_prog_match = any(
            f.get("vcodec") not in (None, "none")
            and f.get("acodec") not in (None, "none")
            and (height == 0 or int(f.get("height") or 0) <= height and int(f.get("height") or 0) >= min(height, 360))
            for f in formats
        )

        # If adaptive split streams exist and either height > 720, video_best, or no matching progressive stream has audio,
        # download video + audio separately and mux losslessly with PyAV.
        if has_adaptive and (height == 0 or height > 720 or not has_prog_match):
            job.status = "downloading"
            v_fmt = (
                f"bestvideo{h_filter}[vcodec^=avc1][ext=mp4]/"
                f"bestvideo{h_filter}[ext=mp4]/"
                f"bestvideo{h_filter}/best{h_filter}"
            )
            a_fmt = "bestaudio[ext=m4a]/bestaudio/best"
            v_tpl = str(td / "video.%(ext)s")
            a_tpl = str(td / "audio.%(ext)s")

            with yt_dlp.YoutubeDL(_base_ydl_opts({
                "format": v_fmt,
                "outtmpl": v_tpl,
                "progress_hooks": [hook],
            }, referer=referer)) as ydl_v:
                ydl_v.download([target_url])

            if job.cancel_event.is_set():
                raise DownloadCancelled("Cancelled")

            with yt_dlp.YoutubeDL(_base_ydl_opts({
                "format": a_fmt,
                "outtmpl": a_tpl,
                "progress_hooks": [hook],
            }, referer=referer)) as ydl_a:
                ydl_a.download([target_url])

            v_files = [p for p in td.glob("video.*") if not p.name.endswith(".part")]
            a_files = [p for p in td.glob("audio.*") if not p.name.endswith(".part")]
            if not v_files or not a_files:
                raise RuntimeError("Downloaded streams could not be located for muxing.")

            job.status = "processing"
            job.percent = 99.0
            self._emit_progress(job)
            dest = _unique_dest_path(target_dir, job.title, ".mp4")
            try:
                pyav_mux_av(v_files[0], a_files[0], dest)
            except Exception:
                if dest.exists():
                    dest.unlink(missing_ok=True)
                dest = _unique_dest_path(target_dir, job.title, ".mkv")
                pyav_mux_av(v_files[0], a_files[0], dest)
            job.output_path = str(dest)
            return

        # Single-file progressive download (720p/480p/360p MP4 or direct video URL)
        prog_fmt = (
            f"best{h_filter}[acodec!=none][vcodec!=none][ext=mp4]/"
            f"best{h_filter}[acodec!=none][vcodec!=none]/best{h_filter}/best"
        )
        out_tpl = str(td / "media.%(ext)s")
        with yt_dlp.YoutubeDL(_base_ydl_opts({
            "format": prog_fmt,
            "outtmpl": out_tpl,
            "progress_hooks": [hook],
        }, referer=referer)) as ydl_p:
            ydl_p.download([target_url])

        dl_files = [p for p in td.glob("media.*") if not p.name.endswith(".part")]
        if not dl_files:
            raise RuntimeError("Download finished but output file was missing.")
        src = dl_files[0]
        dest = _unique_dest_path(target_dir, job.title, src.suffix or ".mp4")
        shutil.move(str(src), str(dest))
        job.output_path = str(dest)

    def _download_audio(
        self,
        job: DownloadJob,
        td: Path,
        target_dir: Path,
        hook: Callable[[dict[str, Any]], None],
    ) -> None:
        out_tpl = str(td / "audio_src.%(ext)s")
        src: Optional[Path] = None

        try:
            with yt_dlp.YoutubeDL(_base_ydl_opts({
                "format": "bestaudio/best",
                "outtmpl": out_tpl,
                "progress_hooks": [hook],
            })) as ydl:
                info = ydl.extract_info(job.url, download=True)
                if isinstance(info, dict) and info.get("title"):
                    job.title = str(info["title"])
            src_files = [p for p in td.glob("audio_src.*") if not p.name.endswith(".part")]
            if src_files:
                src = src_files[0]
        except DownloadCancelled:
            raise
        except Exception:
            found = _discover_direct_or_html_media(job.url)
            target_url = found["media_url"]
            referer = found.get("referer", job.url)
            if found.get("title"):
                job.title = str(found["title"])
                self._emit_progress(job)

            if found["kind"] != "direct":
                try:
                    with yt_dlp.YoutubeDL(_base_ydl_opts({
                        "format": "bestaudio/best",
                        "outtmpl": out_tpl,
                        "progress_hooks": [hook],
                    }, referer=referer)) as ydl:
                        info = ydl.extract_info(target_url, download=True)
                        if isinstance(info, dict) and info.get("title"):
                            job.title = str(info["title"])
                    src_files = [p for p in td.glob("audio_src.*") if not p.name.endswith(".part")]
                    if src_files:
                        src = src_files[0]
                except DownloadCancelled:
                    raise
                except Exception:
                    src = None

            if src is None:
                src = self._download_direct_http(
                    target_url, td, job, referer=referer, default_ext=found.get("ext", ".mp4")
                )

        if src is None:
            raise RuntimeError("Downloaded audio file was missing.")

        if job.quality == "audio_best":
            dest = _unique_dest_path(target_dir, job.title, src.suffix or ".m4a")
            shutil.move(str(src), str(dest))
            job.output_path = str(dest)
            return

        job.status = "processing"
        job.percent = 99.0
        self._emit_progress(job)

        if job.quality == "audio_m4a":
            dest = _unique_dest_path(target_dir, job.title, ".m4a")
            if src.suffix.lower() == ".m4a":
                shutil.move(str(src), str(dest))
            else:
                pyav_extract_audio(src, dest, codec_name="aac", bitrate=256_000)
            job.output_path = str(dest)
            return

        bitrate = 320_000 if job.quality == "audio_mp3_320" else 192_000
        dest = _unique_dest_path(target_dir, job.title, ".mp3")
        pyav_extract_audio(src, dest, codec_name="libmp3lame", bitrate=bitrate)
        job.output_path = str(dest)
