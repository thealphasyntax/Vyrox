"""Regression tests for streaming performance, concurrency, and UI responsiveness fixes."""

from __future__ import annotations

import asyncio
import threading
import time
from fractions import Fraction
from pathlib import Path

import av
from aiortc.codecs import h264 as aiortc_h264

from broadcaster import Broadcaster, QueueTrack, get_gpu_status, install_gpu_h264_encoder
from config import AppConfig
from room import RoomManager


def test_h264_encoder_shared_frame_immutability_and_remb_hysteresis() -> None:
    install_gpu_h264_encoder(lambda: True)
    enc = aiortc_h264.H264Encoder()

    f1 = av.VideoFrame(320, 240, "yuv420p")
    f1.pts = 0
    f1.time_base = Fraction(1, 30)
    f1.pict_type = av.video.frame.PictureType.NONE

    pkts1, _ = enc.encode(f1, force_keyframe=True)
    assert len(pkts1) >= 1
    # Shared source frame must not be mutated across worker threads
    assert f1.pict_type == av.video.frame.PictureType.NONE

    codec_first = enc.codec
    assert codec_first is not None

    # Minor REMB bitrate oscillation (15%) must not tear down/recreate the encoder context
    base_br = enc.target_bitrate
    enc.target_bitrate = int(base_br * 1.15)
    f2 = av.VideoFrame(320, 240, "yuv420p")
    f2.pts = 1
    f2.time_base = Fraction(1, 30)
    enc.encode(f2, force_keyframe=False)
    assert enc.codec is codec_first

    # Resolution change must still reset cleanly
    f3 = av.VideoFrame(640, 360, "yuv420p")
    f3.pts = 2
    f3.time_base = Fraction(1, 30)
    pkts3, _ = enc.encode(f3, force_keyframe=True)
    assert len(pkts3) >= 1
    assert enc.codec is not None and enc.codec.width == 640 and enc.codec.height == 360


def test_config_save_thread_safety(tmp_path: Path) -> None:
    cfg = AppConfig()
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            for step in range(8):
                cfg.last_position = float(idx * 10 + step)
                cfg.save(tmp_path)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    loaded = AppConfig.load(tmp_path)
    assert loaded.port == cfg.port


def test_broadcaster_direct_ram_decode_and_seek_wakeup(tmp_path: Path) -> None:
    sample = tmp_path / "perf.mp4"
    with av.open(str(sample), "w") as out_c:
        vs = out_c.add_stream("libx264", rate=30)
        vs.width, vs.height, vs.pix_fmt = 320, 240, "yuv420p"
        for i in range(30):
            f = av.VideoFrame(320, 240, "yuv420p")
            f.pts = i
            for pkt in vs.encode(f):
                out_c.mux(pkt)
        for pkt in vs.encode(None):
            out_c.mux(pkt)

    status = get_gpu_status(True)
    assert status["decoder"] == "cpu"

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        cfg = AppConfig()
        bc = Broadcaster(loop=loop, get_config=lambda: cfg)
        vt = QueueTrack("video", 16)
        bc.tracks["video"].add(vt)
        bc.start()
        try:
            bc.set_active(True)
            bc.load_file(str(sample), duration=1.0, has_video=True, has_audio=False, paused=False)
            frame = await asyncio.wait_for(vt.recv(), timeout=3.0)
            assert isinstance(frame, av.VideoFrame)
            assert frame.format.name == "yuv420p"

            t0 = time.monotonic()
            bc.seek(0.4)
            await asyncio.sleep(0.05)
            # Seeking should clear & wake rapidly without multi-second stalls
            assert time.monotonic() - t0 < 1.0
        finally:
            bc.stop()

    asyncio.run(_run())


def test_room_collect_stats_and_static_cursor_rules() -> None:
    root = Path(__file__).resolve().parent.parent
    css = (root / "static" / "admin" / "admin.css").read_text(encoding="utf-8")
    html = (root / "static" / "admin" / "index.html").read_text(encoding="utf-8")

    # Cursor must only hide in fullscreen, never in normal windowed desktop mode
    assert ".stage-shell.is-fullscreen.hide-hud{cursor:none}" in css
    assert ".stage-shell.hide-hud{cursor:none}" not in css
    # Custom titlebar uses native Win32 drag instead of pywebview mousemove IPC
    assert "pywebview-drag-region" not in html

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        cfg = AppConfig()
        bc = Broadcaster(loop=loop, get_config=lambda: cfg)
        room = RoomManager(broadcaster=bc, get_config=lambda: cfg)
        stats = await room.collect_stats()
        assert stats == []

    asyncio.run(_run())
