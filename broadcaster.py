"""WebRTC media decoding & broadcast engine preserving separate audio/video clocks."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Optional

import av
from av.video.reformatter import VideoReformatter
from aiortc import MediaStreamTrack
from aiortc.codecs import h264 as aiortc_h264

from config import APP_NAME
from media import primary_video_streams

logger = logging.getLogger(APP_NAME + ".broadcaster")

ORIGIN = time.monotonic()


@dataclass(frozen=True)
class _GpuEncoderSpec:
    name: str
    label: str
    options: dict[str, str]


_GPU_PROBE_LOCK = threading.Lock()
_GPU_PROBED = False
_HW_ENCODER: Optional[_GpuEncoderSpec] = None
_HW_DECODER: Optional[str] = None
_HW_DECODER_LABEL: str = "CPU"
_GPU_ENC_FAILED_RUNTIME = False
_GPU_ENABLED_FN: Callable[[], bool] = lambda: True
_H264_PATCHED = False

_ENCODER_CANDIDATES: tuple[_GpuEncoderSpec, ...] = (
    _GpuEncoderSpec(
        "h264_nvenc",
        "NVIDIA NVENC",
        {
            "preset": "p2",
            "tune": "ll",
            "zerolatency": "1",
            "rc": "cbr",
            "bf": "0",
            "delay": "0",
            "rc-lookahead": "0",
            "forced-idr": "1",
            "repeat-headers": "1",
        },
    ),
    _GpuEncoderSpec(
        "h264_qsv",
        "Intel QuickSync",
        {"look_ahead": "0", "async_depth": "1", "bf": "0"},
    ),
    _GpuEncoderSpec(
        "h264_amf",
        "AMD AMF",
        {"usage": "ultralowlatency", "quality": "speed", "bf": "0"},
    ),
)

_DECODER_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("d3d11va", "D3D11VA"),
    ("dxva2", "DXVA2"),
    ("cuda", "NVIDIA CUDA"),
    ("qsv", "Intel QSV"),
) if os.name == "nt" else (
    ("videotoolbox", "VideoToolbox"),
    ("vaapi", "VAAPI"),
    ("cuda", "NVIDIA CUDA"),
)


def _probe_hw_encoder() -> Optional[_GpuEncoderSpec]:
    for spec in _ENCODER_CANDIDATES:
        ctx = None
        try:
            ctx = av.CodecContext.create(spec.name, "w")
            ctx.width = 640
            ctx.height = 360
            ctx.bit_rate = 1_500_000
            ctx.pix_fmt = "yuv420p"
            ctx.framerate = Fraction(30, 1)
            ctx.time_base = Fraction(1, 30)
            ctx.gop_size = 30
            ctx.max_b_frames = 0
            ctx.options = dict(spec.options)
            total = 0
            for idx in range(2):
                frame = av.VideoFrame(640, 360, "yuv420p")
                frame.pts = idx
                frame.time_base = Fraction(1, 30)
                for p in ctx.encode(frame):
                    total += len(bytes(p))
            if total > 0:
                return spec
        except Exception:
            continue
        finally:
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
    return None


def _probe_hw_decoder() -> tuple[Optional[str], str]:
    try:
        from av.codec.hwaccel import HWAccel, hwdevices_available
    except Exception:
        return None, "CPU"

    try:
        avail = set(hwdevices_available())
    except Exception:
        return None, "CPU"

    with tempfile.TemporaryDirectory(prefix="wt_hwprobe_") as td:
        sample = Path(td) / "probe.mp4"
        try:
            with av.open(str(sample), "w") as out_c:
                s = out_c.add_stream("libx264", rate=30)
                s.width, s.height, s.pix_fmt = 320, 180, "yuv420p"
                f = av.VideoFrame(320, 180, "yuv420p")
                f.pts = 0
                for p in s.encode(f):
                    out_c.mux(p)
                for p in s.encode(None):
                    out_c.mux(p)
        except Exception:
            return None, "CPU"

        for dev, label in _DECODER_CANDIDATES:
            if dev not in avail:
                continue
            try:
                hwa = HWAccel(device_type=dev, allow_software_fallback=False)
                with av.open(str(sample), hwaccel=hwa) as c:
                    vs = c.streams.video[0]
                    for pkt in c.demux(vs):
                        for fr in pkt.decode():
                            _ = fr.reformat(width=160, height=90, format="yuv420p")
                            return dev, label
            except Exception:
                continue
    return None, "CPU"


def probe_gpu_capabilities() -> dict[str, Any]:
    """Detect working GPU H.264 encoder and hardware video decoder once per process."""
    global _GPU_PROBED, _HW_ENCODER, _HW_DECODER, _HW_DECODER_LABEL
    with _GPU_PROBE_LOCK:
        if not _GPU_PROBED:
            _HW_ENCODER = _probe_hw_encoder()
            _HW_DECODER, _HW_DECODER_LABEL = _probe_hw_decoder()
            _GPU_PROBED = True
            logger.info(
                "GPU probe complete: encoder=%s, decoder=%s",
                _HW_ENCODER.name if _HW_ENCODER else "libx264 (CPU)",
                _HW_DECODER or "CPU",
            )
    return get_gpu_status(True)


def get_gpu_status(enabled: bool = True) -> dict[str, Any]:
    enc = _HW_ENCODER if (enabled and not _GPU_ENC_FAILED_RUNTIME) else None
    return {
        "enabled": bool(enabled),
        "hw_encoder_available": _HW_ENCODER is not None,
        "hw_decoder_available": _HW_DECODER is not None,
        "encoder": enc.name if enc else "libx264",
        "encoder_label": enc.label if enc else "CPU (libx264)",
        "decoder": "cpu",
        "decoder_label": "CPU (Direct RAM)",
        "active": bool(enabled and enc is not None),
    }


def _create_hwaccel_for_open(enabled: bool) -> Any:
    if not enabled or not _HW_DECODER:
        return None
    try:
        from av.codec.hwaccel import HWAccel

        return HWAccel(device_type=_HW_DECODER, allow_software_fallback=True)
    except Exception:
        return None


def _clone_video_frame_with_pict_type(frame: av.VideoFrame, pict_type: Any) -> av.VideoFrame:
    """Create an independent VideoFrame copy so concurrent encoders never mutate shared C frames."""
    copy_frame = av.VideoFrame(frame.width, frame.height, frame.format.name)
    for src_plane, dst_plane in zip(frame.planes, copy_frame.planes):
        dst_plane.update(bytes(src_plane))
    copy_frame.pts = frame.pts
    copy_frame.time_base = frame.time_base
    copy_frame.pict_type = pict_type
    return copy_frame


def install_gpu_h264_encoder(get_enabled_fn: Callable[[], bool]) -> dict[str, Any]:
    """Patch aiortc's H264Encoder to use GPU hardware encoding when enabled and available."""
    global _GPU_ENABLED_FN, _H264_PATCHED, _GPU_ENC_FAILED_RUNTIME
    _GPU_ENABLED_FN = get_enabled_fn
    probe_gpu_capabilities()
    if _H264_PATCHED:
        return get_gpu_status(bool(get_enabled_fn()))

    orig_encode_frame = aiortc_h264.H264Encoder._encode_frame

    def _gpu_encode_frame(self: Any, frame: av.VideoFrame, force_keyframe: bool):
        global _GPU_ENC_FAILED_RUNTIME
        use_gpu = bool(_GPU_ENABLED_FN()) and _HW_ENCODER is not None and not _GPU_ENC_FAILED_RUNTIME
        want_codec = _HW_ENCODER.name if (use_gpu and _HW_ENCODER is not None) else "libx264"
        cur_codec = getattr(self, "_wt_enc_name", None)
        if self.codec is not None and cur_codec is not None and cur_codec != want_codec:
            self.reset()
            self._wt_last_reset_at = time.monotonic()

        want_pict = (
            av.video.frame.PictureType.I
            if force_keyframe
            else av.video.frame.PictureType.NONE
        )
        # Never mutate shared frame.pict_type across peer encoder threads.
        enc_input = (
            frame
            if frame.pict_type == want_pict
            else _clone_video_frame_with_pict_type(frame, want_pict)
        )

        if want_codec == "libx264":
            self._wt_enc_name = "libx264"
            yield from orig_encode_frame(self, enc_input, force_keyframe)
            return

        assert _HW_ENCODER is not None
        if self.codec is not None:
            res_changed = (
                frame.width != self.codec.width
                or frame.height != self.codec.height
            )
            br_delta = abs(self.target_bitrate - self.codec.bit_rate) / max(1, self.codec.bit_rate)
            now = time.monotonic()
            last_reset = getattr(self, "_wt_last_reset_at", 0.0)
            # Avoid tearing down NVENC (~70ms stall + frame reset) on small/frequent REMB swings.
            if res_changed or (br_delta > 0.30 and (now - last_reset) >= 3.0):
                self.reset()
                self._wt_last_reset_at = now

        try:
            if self.codec is None:
                ctx = av.CodecContext.create(_HW_ENCODER.name, "w")
                ctx.width = enc_input.width
                ctx.height = enc_input.height
                ctx.bit_rate = self.target_bitrate
                ctx.pix_fmt = "yuv420p"
                ctx.framerate = Fraction(aiortc_h264.MAX_FRAME_RATE, 1)
                ctx.time_base = Fraction(1, aiortc_h264.MAX_FRAME_RATE)
                ctx.gop_size = aiortc_h264.MAX_FRAME_RATE
                ctx.max_b_frames = 0
                ctx.options = dict(_HW_ENCODER.options)
                self.codec = ctx
                self._wt_enc_name = _HW_ENCODER.name
                self._wt_last_reset_at = time.monotonic()

            data_to_send = b""
            for package in self.codec.encode(enc_input):
                data_to_send += bytes(package)
            if data_to_send:
                yield from self._split_bitstream(data_to_send)
            return
        except Exception as exc:
            logger.warning("GPU encoder %s failed (%s); falling back to libx264", _HW_ENCODER.name, exc)
            _GPU_ENC_FAILED_RUNTIME = True
            self.reset()
            self._wt_enc_name = "libx264"
            self._wt_last_reset_at = time.monotonic()
            yield from orig_encode_frame(self, enc_input, force_keyframe)

    aiortc_h264.H264Encoder._encode_frame = _gpu_encode_frame  # type: ignore[method-assign]
    _H264_PATCHED = True
    return get_gpu_status(bool(get_enabled_fn()))


def output_size(frame: av.VideoFrame, vs: Any, max_width: int, max_height: int) -> tuple[int, int]:
    """
    Output size that keeps the file's ORIGINAL display aspect ratio.
    Takes the pixel aspect ratio (SAR) into account so anamorphic files
    are not stretched, and never upscales.
    """
    sar = None
    for obj in (frame, vs, getattr(vs, "codec_context", None)):
        v = getattr(obj, "sample_aspect_ratio", None) if obj is not None else None
        if v:
            sar = v
            break
    try:
        sar_f = float(sar) if sar else 1.0
    except Exception:
        sar_f = 1.0
    if sar_f <= 0:
        sar_f = 1.0

    dw = frame.width * sar_f  # display width in square pixels
    dh = float(frame.height)
    scale = min(1.0, max_width / dw, max_height / dh)
    w = max(2, int(round(dw * scale)) // 2 * 2)
    h = max(2, int(round(dh * scale)) // 2 * 2)
    return w, h


class QueueTrack(MediaStreamTrack):
    """A track fed by the broadcaster. Drops the oldest frame if a viewer lags."""

    def __init__(self, kind: str, maxsize: int) -> None:
        super().__init__()
        self.kind = kind
        self.q: asyncio.Queue[Any] = asyncio.Queue(maxsize=maxsize)

    def push(self, frame: Any) -> None:
        if self.readyState != "live":
            return
        if self.q.full():
            try:
                self.q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.q.put_nowait(frame)
        except asyncio.QueueFull:
            pass

    def clear(self) -> None:
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def recv(self) -> Any:
        return await self.q.get()


def _make_blank_frame(width: int = 640, height: int = 360) -> av.VideoFrame:
    """Create a dark slate yuv420p frame for audio-only media playback."""
    frame = av.VideoFrame(width, height, "yuv420p")
    # Fill Y=24 (dark slate), U=128, V=128 (neutral)
    frame.planes[0].update(bytes([24]) * (frame.planes[0].line_size * height))
    uv_bytes = bytes([128]) * (frame.planes[1].line_size * (height // 2))
    frame.planes[1].update(uv_bytes)
    frame.planes[2].update(uv_bytes)
    return frame


class Broadcaster:
    """
    Audio and video are decoded in two separate threads that follow one shared
    playback clock. Supports live hot-swapping, live quality tuning, and audio
    stream switching without renegotiating viewer peer connections.
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        get_config: Callable[[], Any],
        on_eof: Optional[Callable[[int], None]] = None,
        on_error: Optional[Callable[[str, str], None]] = None,
        on_fatal_error: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.loop = loop
        self._get_config = get_config
        self._on_eof = on_eof
        self._on_error = on_error
        self._on_fatal_error = on_fatal_error

        self.tracks: dict[str, set[QueueTrack]] = {"video": set(), "audio": set()}

        # Shared playback clock & hot-swap state
        self.lock = threading.RLock()
        self._clock_cv = threading.Condition(self.lock)
        self.path: Optional[str] = None
        self.duration: float = 0.0
        self.has_video: bool = False
        self.has_audio: bool = False
        self.audio_stream_idx: int = 0

        self.paused: bool = False
        self.active: bool = False
        self.gen: int = 0       # bumps on seek or file change
        self.epoch: int = 0     # bumps on seek/pause/play/file change -> audio re-anchors PTS
        self.file_gen: int = 0  # bumps when file changes or unloads
        self.audio_gen: int = 0 # bumps when audio stream index changes
        self.seek_target: float = 0.0
        self.audio_seek_override: Optional[float] = None
        self.base_media: float = 0.0
        self.base_wall: float = time.monotonic()
        self.stopping: bool = False
        self._eof_notified_gen: tuple[int, int] = (-1, -1)
        self._eof_streams: set[str] = set()
        self._last_eof_wait_wall: float = 0.0
        self._error_counts: dict[str, tuple[int, int]] = {}

        self._last_v_pts: int = 0
        self._last_a_pts: int = 0

        # Live telemetry
        self._stats_lock = threading.Lock()
        self._v_timestamps: deque[float] = deque(maxlen=120)
        self.frames_dropped: int = 0
        self.frames_emitted: int = 0
        self.last_error: Optional[str] = None
        self.started_at: float = time.monotonic()

        self.threads = [
            threading.Thread(
                target=self._worker,
                args=("video", self._video_worker),
                name="BroadcasterVideo",
                daemon=True,
            ),
            threading.Thread(
                target=self._worker,
                args=("audio", self._audio_worker),
                name="BroadcasterAudio",
                daemon=True,
            ),
        ]

    # ---------- lifecycle ----------
    def start(self) -> None:
        for t in self.threads:
            t.start()

    def stop(self) -> None:
        with self._clock_cv:
            self.stopping = True
            self._clock_cv.notify_all()
        for t in self.threads:
            t.join(timeout=2.5)

    # ---------- file loading / hot-swap ----------
    def load_file(
        self,
        path: str,
        *,
        duration: float,
        has_video: bool,
        has_audio: bool,
        audio_stream_idx: int = 0,
        start_pos: float = 0.0,
        paused: bool = False,
    ) -> int:
        """Hot-swap the playing media file without dropping viewer PeerConnections."""
        pos = max(0.0, float(start_pos))
        if duration:
            pos = min(pos, max(0.0, duration - 0.2))
        with self.lock:
            self.path = path
            self.duration = float(duration or 0.0)
            self.has_video = bool(has_video)
            self.has_audio = bool(has_audio)
            self.audio_stream_idx = max(0, int(audio_stream_idx))
            self.seek_target = pos
            self.audio_seek_override = None
            self.base_media = pos
            self.base_wall = time.monotonic()
            self.paused = bool(paused)
            self.file_gen += 1
            self.audio_gen += 1
            self.gen += 1
            self.epoch += 1
            self._eof_notified_gen = (-1, -1)
            self._eof_streams.clear()
            self._error_counts.clear()
            new_fg = self.file_gen
            self._clock_cv.notify_all()

        with self._stats_lock:
            self.last_error = None
        self._flush_tracks_threadsafe()
        return new_fg

    def unload(self) -> None:
        """Stop current playback and return broadcaster to idle lobby state."""
        with self.lock:
            self.path = None
            self.duration = 0.0
            self.has_video = False
            self.has_audio = False
            self.seek_target = 0.0
            self.base_media = 0.0
            self.base_wall = time.monotonic()
            self.paused = False
            self.file_gen += 1
            self.audio_gen += 1
            self.gen += 1
            self.epoch += 1
            self._clock_cv.notify_all()
        self._flush_tracks_threadsafe()

    def set_audio_stream(self, audio_stream_idx: int) -> None:
        """Switch audio track on the current file at the current playback position."""
        with self.lock:
            if not self.path or not self.has_audio:
                return
            self.audio_stream_idx = max(0, int(audio_stream_idx))
            self.audio_seek_override = self._now_locked()
            self.audio_gen += 1
            self.epoch += 1
            self._clock_cv.notify_all()
        self._flush_kind_threadsafe("audio")

    # ---------- clock control ----------
    def _now_locked(self) -> float:
        if self.paused or not self.active:
            return self.base_media
        return self.base_media + (time.monotonic() - self.base_wall)

    def media_now(self) -> float:
        with self.lock:
            return self._now_locked()

    @property
    def position(self) -> float:
        with self.lock:
            if self.path is None:
                return 0.0
            t = self._now_locked()
            return min(t, self.duration) if self.duration else max(0.0, t)

    def _seek_locked(self, t: float) -> None:
        self.seek_target = t
        self.audio_seek_override = None
        self.base_media = t
        self.base_wall = time.monotonic()
        self.gen += 1
        self.epoch += 1
        self._eof_notified_gen = (-1, -1)
        self._eof_streams.clear()

    def seek(self, t: float) -> None:
        with self.lock:
            if self.path is None:
                return
            if self.duration:
                t = min(t, max(0.0, self.duration - 0.2))
            t = max(0.0, float(t))
            self._seek_locked(t)
            self._clock_cv.notify_all()
        self._flush_tracks_threadsafe()

    def pause(self) -> None:
        with self.lock:
            if not self.paused:
                self.base_media = self._now_locked()
                self.paused = True
                self.epoch += 1
                self._clock_cv.notify_all()

    def play(self) -> None:
        with self.lock:
            if self.paused:
                self.base_wall = time.monotonic()
                self.paused = False
                self.epoch += 1
                self._clock_cv.notify_all()

    def set_active(self, active: bool) -> None:
        with self.lock:
            new_active = bool(active)
            if new_active == self.active:
                return
            if new_active:
                self.base_wall = time.monotonic()
            else:
                if not self.paused:
                    self.base_media = self._now_locked()
            self.active = new_active
            self._clock_cv.notify_all()

    # ---------- track dispatch ----------
    def _emit(self, kind: str, frame: Any) -> None:
        for track in list(self.tracks[kind]):
            track.push(frame)

    def _emit_threadsafe(self, kind: str, frame: Any) -> None:
        try:
            self.loop.call_soon_threadsafe(self._emit, kind, frame)
        except RuntimeError:
            pass

    def _flush(self, kind: Optional[str] = None) -> None:
        kinds = (kind,) if kind else ("video", "audio")
        for k in kinds:
            for track in list(self.tracks[k]):
                track.clear()

    def _flush_tracks_threadsafe(self) -> None:
        try:
            self.loop.call_soon_threadsafe(self._flush, None)
        except RuntimeError:
            pass

    def _flush_kind_threadsafe(self, kind: str) -> None:
        try:
            self.loop.call_soon_threadsafe(self._flush, kind)
        except RuntimeError:
            pass

    def _notify_eof(self, file_gen: int) -> None:
        if self._on_eof is None:
            return
        try:
            self.loop.call_soon_threadsafe(self._on_eof, file_gen)
        except RuntimeError:
            pass

    def _notify_error(self, where: str, tb_str: str) -> None:
        with self._stats_lock:
            self.last_error = f"{where}: {tb_str.splitlines()[-1] if tb_str.strip() else 'Error'}"
        if self._on_error is None:
            return
        try:
            self.loop.call_soon_threadsafe(self._on_error, where, tb_str)
        except RuntimeError:
            pass

    def get_telemetry(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._stats_lock:
            cutoff = now - 1.0
            recent = [ts for ts in self._v_timestamps if ts >= cutoff]
            return {
                "encode_fps": round(float(len(recent)), 1),
                "frames_dropped": self.frames_dropped,
                "frames_emitted": self.frames_emitted,
                "uptime_sec": round(now - self.started_at, 1),
                "last_error": self.last_error,
            }

    # ---------- worker helpers ----------
    def _notify_fatal_error(self, where: str, message: str) -> None:
        if self._on_fatal_error is not None:
            try:
                self.loop.call_soon_threadsafe(self._on_fatal_error, where, message)
            except RuntimeError:
                pass

    def _worker(self, name: str, fn: Callable[[], None]) -> None:
        # Never let a worker die silently: log full traceback, report to UI, and retry.
        while not self.stopping:
            cur_fg = self.file_gen
            try:
                fn()
                self._error_counts[name] = (cur_fg, 0)
            except Exception as exc:
                tb = traceback.format_exc()
                logger.error("Broadcaster %s worker error:\n%s", name, tb)
                self._notify_error(f"{name} worker", tb)
                prev_fg, cnt = self._error_counts.get(name, (-1, 0))
                cnt = (cnt + 1) if prev_fg == cur_fg else 1
                self._error_counts[name] = (cur_fg, cnt)
                if cnt >= 3 and self.path is not None and self.file_gen == cur_fg:
                    self._error_counts[name] = (cur_fg, 0)
                    self._notify_fatal_error(f"{name} worker", f"Playback stopped after repeated errors: {exc}")
                time.sleep(1.0)

    def _wait_ready(self) -> Optional[tuple[str, int, bool, bool, int]]:
        with self._clock_cv:
            while not self.stopping:
                if self.path is not None and self.active:
                    return (
                        self.path,
                        self.file_gen,
                        self.has_video,
                        self.has_audio,
                        self.audio_stream_idx,
                    )
                self._clock_cv.wait(timeout=0.05)
        return None

    def _snapshot(self) -> tuple[int, float, int, int]:
        with self.lock:
            return self.gen, self.seek_target, self.file_gen, self.audio_gen

    def _wait_media(
        self,
        ft: float,
        gen: int,
        file_gen: int,
        preview_ok: bool,
        *,
        audio_gen: Optional[int] = None,
    ) -> Optional[float]:
        """
        Block until the shared clock reaches media time `ft`.
        Returns seconds late (>= 0), or None if seek/file-swap/stopping interrupted.
        """
        with self._clock_cv:
            while True:
                if self.stopping or self.gen != gen or self.file_gen != file_gen:
                    return None
                if audio_gen is not None and self.audio_gen != audio_gen:
                    return None
                if self.active:
                    if self.paused:
                        if preview_ok:
                            return 0.0
                        self._clock_cv.wait(timeout=0.05)
                        continue
                    d = ft - self._now_locked()
                    if d <= 0.002:
                        return max(0.0, -d)
                    wait_s = max(0.001, d - 0.0015) if d > 0.004 else d
                    self._clock_cv.wait(timeout=min(wait_s, 0.25))
                    continue
                self._clock_cv.wait(timeout=0.05)

    def _finish(self, gen: int, file_gen: int, stream_name: Optional[str] = None) -> None:
        """Reached EOF: wait for active streams and the clock to catch up, then trigger EOF once."""
        if stream_name:
            with self.lock:
                if self.gen == gen and self.file_gen == file_gen:
                    if stream_name not in self._eof_streams:
                        self._eof_streams.add(stream_name)
                        self._last_eof_wait_wall = time.monotonic()

        while not self.stopping and self.gen == gen and self.file_gen == file_gen:
            if self.paused:
                time.sleep(0.05)
                continue
            with self.lock:
                expected: set[str] = set()
                if self.has_video:
                    expected.add("video")
                if self.has_audio:
                    expected.add("audio")
                all_streams_eof = (
                    not stream_name
                    or not expected
                    or expected.issubset(self._eof_streams)
                    or (time.monotonic() - self._last_eof_wait_wall > 2.5 and self.media_now() >= (self.duration or 0.0) - 0.1)
                )
            if not all_streams_eof:
                time.sleep(0.03)
                continue
            if self.duration and self.media_now() < self.duration - 0.1:
                time.sleep(0.02)
                continue
            should_notify = False
            with self.lock:
                if (
                    self.gen == gen
                    and self.file_gen == file_gen
                    and self._eof_notified_gen != (file_gen, gen)
                ):
                    self._eof_notified_gen = (file_gen, gen)
                    should_notify = True
            if should_notify:
                if self._on_eof is not None:
                    self._notify_eof(file_gen)
                else:
                    with self.lock:
                        if self.gen == gen and self.file_gen == file_gen:
                            self._seek_locked(0.0)
            # Wait briefly for on_eof callback to advance/seek/unload
            while (
                not self.stopping
                and self.gen == gen
                and self.file_gen == file_gen
                and not self.paused
            ):
                time.sleep(0.02)
            return

    # ---------- video worker ----------
    def _video_worker(self) -> None:
        while not self.stopping:
            ready = self._wait_ready()
            if ready is None:
                break
            path, file_gen, has_video, _, _ = ready
            if not has_video:
                self._audio_only_video_placeholder(file_gen)
                continue
            self._video_play(path, file_gen)

    def _audio_only_video_placeholder(self, file_gen: int) -> None:
        """Emit a lightweight 1 fps slate frame so <video> never stalls audio-only files."""
        next_emit = time.monotonic()
        while not self.stopping and self.file_gen == file_gen:
            if not self.active:
                time.sleep(0.05)
                next_emit = time.monotonic()
                continue
            now = time.monotonic()
            if now >= next_emit:
                out = _make_blank_frame(640, 360)
                raw_pts = int((now - ORIGIN) * 90000)
                v_pts = max(self._last_v_pts + 1, raw_pts)
                self._last_v_pts = v_pts
                out.pts = v_pts
                out.time_base = Fraction(1, 90000)
                self._emit_threadsafe("video", out)
                next_emit = now + 1.0
            time.sleep(0.05)

    def _video_play(self, path: str, file_gen: int) -> None:
        cfg_open = self._get_config()
        # Direct multi-threaded CPU decode into RAM avoids D3D11VA PCIe readback
        # (~2.2x faster at 1080p/4K) and prevents GPU contention with NVENC/WebView2.
        try:
            c = av.open(str(path))
        except Exception:
            hwaccel = _create_hwaccel_for_open(bool(getattr(cfg_open, "use_gpu", True)))
            if hwaccel is not None:
                c = av.open(str(path), hwaccel=hwaccel)
            else:
                raise
        try:
            v_streams = primary_video_streams(c)
            if not v_streams:
                return
            vs = v_streams[0]
            vs.thread_type = "AUTO"  # multi-threaded decoding
            try:
                vs.thread_count = 0
            except Exception:
                pass
            reformatter = VideoReformatter()
            while not self.stopping and self.file_gen == file_gen:
                if not self.active:
                    with self._clock_cv:
                        self._clock_cv.wait(timeout=0.05)
                    continue
                gen, start, cur_fg, _ = self._snapshot()
                if cur_fg != file_gen:
                    break
                try:
                    c.seek(int(start * 1_000_000))
                except Exception:
                    if start > 0.05:
                        raise

                last_v = -1.0
                shown = False
                changed = False

                for packet in c.demux(vs):
                    if self.stopping or self.gen != gen or self.file_gen != file_gen:
                        changed = True
                        break
                    for frame in packet.decode():
                        if frame.pts is None:
                            continue
                        ft = float(frame.pts * frame.time_base)
                        if ft < start - 0.001:
                            continue  # pre-roll before seek point

                        cfg = self._get_config()
                        max_fps = max(10, int(cfg.max_fps))
                        min_vdt = 1.0 / max_fps - 0.002
                        if last_v >= 0.0 and ft - last_v < min_vdt:
                            continue  # cap the frame rate

                        if shown and (self.media_now() - ft) > float(cfg.late_drop):
                            with self._stats_lock:
                                self.frames_dropped += 1
                            continue  # already late: skip before scaling or waiting

                        # Scale/convert before waiting on clock so frame emits with minimal jitter.
                        w, h = output_size(frame, vs, int(cfg.max_width), int(cfg.max_height))
                        out = reformatter.reformat(frame, width=w, height=h, format="yuv420p")

                        late = self._wait_media(ft, gen, file_gen, preview_ok=not shown)
                        if late is None:
                            changed = True
                            break

                        cfg = self._get_config()
                        if shown and late > float(cfg.late_drop):
                            with self._stats_lock:
                                self.frames_dropped += 1
                            continue  # delayed on clock: skip emission

                        emit_wall = time.monotonic()
                        raw_pts = int((emit_wall - late - ORIGIN) * 90000)
                        v_pts = max(self._last_v_pts + 1, raw_pts)
                        self._last_v_pts = v_pts
                        out.pts = v_pts
                        out.time_base = Fraction(1, 90000)
                        out.pict_type = av.video.frame.PictureType.NONE
                        self._emit_threadsafe("video", out)

                        with self._stats_lock:
                            self._v_timestamps.append(emit_wall)
                            self.frames_emitted += 1
                        last_v = ft
                        shown = True
                    if changed:
                        break

                if not changed:
                    self._finish(gen, file_gen, "video")
        finally:
            c.close()

    # ---------- audio worker ----------
    def _audio_worker(self) -> None:
        while not self.stopping:
            ready = self._wait_ready()
            if ready is None:
                break
            path, file_gen, _, has_audio, _ = ready
            if not has_audio:
                with self._clock_cv:
                    while not self.stopping and self.file_gen == file_gen:
                        self._clock_cv.wait(timeout=0.05)
                continue
            self._audio_play(path, file_gen)

    def _audio_play(self, path: str, file_gen: int) -> None:
        c = av.open(str(path))
        try:
            a_streams = list(c.streams.audio)
            if not a_streams:
                return
            while not self.stopping and self.file_gen == file_gen:
                if not self.active:
                    with self._clock_cv:
                        self._clock_cv.wait(timeout=0.05)
                    continue
                gen, start, cur_fg, audio_gen = self._snapshot()
                if cur_fg != file_gen:
                    break
                with self.lock:
                    a_idx = min(max(0, self.audio_stream_idx), len(a_streams) - 1)
                    if self.audio_seek_override is not None:
                        start = self.audio_seek_override
                        self.audio_seek_override = None
                aus = a_streams[a_idx]
                try:
                    c.seek(int(start * 1_000_000))
                except Exception:
                    if start > 0.05:
                        raise

                # Resample to s16 stereo 48 kHz and read exact 20 ms (960-sample) Opus chunks
                resampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)
                fifo = av.AudioFifo()
                a_pts: Optional[int] = None
                epoch: Optional[int] = None
                changed = False

                for packet in c.demux(aus):
                    if (
                        self.stopping
                        or self.gen != gen
                        or self.file_gen != file_gen
                        or self.audio_gen != audio_gen
                    ):
                        changed = True
                        break
                    for frame in packet.decode():
                        if frame.pts is None:
                            continue
                        ft = float(frame.pts * frame.time_base)
                        if ft < start - 0.001:
                            continue

                        late = self._wait_media(
                            ft, gen, file_gen, preview_ok=False, audio_gen=audio_gen
                        )
                        if late is None:
                            changed = True
                            break
                        if self.epoch != epoch:
                            epoch = self.epoch
                            a_pts = None

                        res = resampler.resample(frame)
                        if res is None:
                            res = []
                        elif not isinstance(res, list):
                            res = [res]
                        for r in res:
                            r.pts = None
                            fifo.write(r)

                        while True:
                            chunk = fifo.read(960)
                            if chunk is None:
                                break
                            if a_pts is None:
                                raw_a = int((time.monotonic() - late - ORIGIN) * 48000)
                                a_pts = max(self._last_a_pts + 960, raw_a)
                            chunk.pts = a_pts
                            chunk.time_base = Fraction(1, 48000)
                            self._last_a_pts = a_pts
                            a_pts += 960
                            self._emit_threadsafe("audio", chunk)
                    if changed:
                        break

                if not changed:
                    self._finish(gen, file_gen, "audio")
        finally:
            c.close()
