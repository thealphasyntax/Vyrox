"""Integration tests for server isolation, media probing, subtitles, broadcaster hot-swap, and QR output."""

from __future__ import annotations

import asyncio
import math
import struct
from fractions import Fraction
from pathlib import Path

import aiohttp
import av
from PIL import Image

from admin_api import AppContext, render_qr_png_bytes, render_qr_svg_bytes
from broadcaster import Broadcaster, QueueTrack, output_size
from config import AppConfig, EventLogStore
from media import cue_at, get_or_create_thumbnail, parse_srt, parse_vtt, probe_media


def _make_sample_video(path: Path, *, width: int = 320, height: int = 240, seconds: float = 1.5, with_audio: bool = True) -> None:
    with av.open(str(path), mode="w") as container:
        v_stream = container.add_stream("libx264", rate=15)
        v_stream.width = width
        v_stream.height = height
        v_stream.pix_fmt = "yuv420p"

        a_stream = None
        if with_audio:
            a_stream = container.add_stream("aac", rate=48000)

        n_frames = int(seconds * 15)
        for i in range(n_frames):
            c = (i * 12) % 255
            img = Image.new("RGB", (width, height), (c, (c + 60) % 255, (c + 120) % 255))
            frame = av.VideoFrame.from_image(img)
            for pkt in v_stream.encode(frame):
                container.mux(pkt)
        for pkt in v_stream.encode():
            container.mux(pkt)

        if a_stream is not None:
            total_samples = int(seconds * 48000)
            chunk = 1024
            for offset in range(0, total_samples, chunk):
                pcm = bytearray()
                for j in range(chunk):
                    t = (offset + j) / 48000.0
                    s = int(0.2 * math.sin(2.0 * math.pi * 440.0 * t) * 32767.0)
                    pcm += struct.pack("<hh", s, s)
                af = av.AudioFrame(format="s16", layout="stereo", samples=chunk)
                af.sample_rate = 48000
                af.planes[0].update(bytes(pcm))
                af.pts = offset
                af.time_base = Fraction(1, 48000)
                for pkt in a_stream.encode(af):
                    container.mux(pkt)
            for pkt in a_stream.encode():
                container.mux(pkt)


def test_probe_thumbnail_subtitles_and_qr(tmp_path: Path) -> None:
    vid = tmp_path / "Sample Video (2026).mp4"
    _make_sample_video(vid, width=320, height=240, seconds=1.2, with_audio=True)
    srt = tmp_path / "Sample Video (2026).en.srt"
    srt.write_text("1\n00:00:00,100 --> 00:00:01,000\n<i>Hello</i> World!\n", encoding="utf-8")

    info = probe_media(vid)
    assert info.has_video and info.has_audio
    assert info.width == 320 and info.height == 240
    assert len(info.audio_tracks) == 1
    assert len(info.sidecar_subtitles) == 1

    thumb = get_or_create_thumbnail(vid, tmp_path / "thumbs", thumb_key=info.thumb_key)
    assert thumb.exists() and thumb.stat().st_size > 100

    cues = parse_srt(srt.read_text(encoding="utf-8"))
    assert cue_at(cues, 0.5) == "Hello World!"
    assert cue_at(cues, 1.5) == ""

    vtt = parse_vtt("WEBVTT\n\n00:00:01.000 --> 00:00:02.500\nLine one\nLine two\n")
    assert cue_at(vtt, 1.5) == "Line one\nLine two"

    svg = render_qr_svg_bytes("http://192.168.1.10:8080/")
    assert b"<svg" in svg
    png = render_qr_png_bytes("http://192.168.1.10:8080/")
    assert png.startswith(b"\x89PNG")


def test_output_size_respects_sar_and_no_upscale() -> None:
    class FakeVS:
        sample_aspect_ratio = Fraction(4, 3)

    frame = av.VideoFrame(720, 480, "yuv420p")
    w, h = output_size(frame, FakeVS(), 1920, 1080)
    # 720 * 4/3 = 960 -> never upscales beyond 960x480
    assert (w, h) == (960, 480)

    w2, h2 = output_size(frame, FakeVS(), 640, 540)
    assert w2 <= 640 and h2 <= 540
    assert w2 % 2 == 0 and h2 % 2 == 0


def test_broadcaster_decodes_and_hotswaps_audio_960_chunks(tmp_path: Path) -> None:
    v1 = tmp_path / "clip1 (av).mp4"
    v2 = tmp_path / "clip2 (video_only).mp4"
    _make_sample_video(v1, width=320, height=240, seconds=1.2, with_audio=True)
    _make_sample_video(v2, width=400, height=224, seconds=1.0, with_audio=False)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        cfg = AppConfig()
        bc = Broadcaster(loop=loop, get_config=lambda: cfg)
        vt = QueueTrack("video", 16)
        at = QueueTrack("audio", 64)
        bc.tracks["video"].add(vt)
        bc.tracks["audio"].add(at)
        bc.start()
        try:
            bc.set_active(True)
            bc.load_file(str(v1), duration=1.2, has_video=True, has_audio=True)

            vf = await asyncio.wait_for(vt.recv(), timeout=5.0)
            af = await asyncio.wait_for(at.recv(), timeout=5.0)
            assert vf.width == 320 and vf.height == 240
            assert af.samples == 960 and af.sample_rate == 48000

            # Hot-swap to second video-only file on same QueueTracks
            fg2 = bc.load_file(str(v2), duration=1.0, has_video=True, has_audio=False)
            assert fg2 > 1
            got_new_size = False
            for _ in range(30):
                f = await asyncio.wait_for(vt.recv(), timeout=5.0)
                if f.width == 400 and f.height == 224:
                    got_new_size = True
                    break
            assert got_new_size
        finally:
            vt.stop()
            at.stop()
            bc.stop()

    asyncio.run(_run())


def test_viewer_and_admin_server_isolation_and_auth(tmp_path: Path) -> None:
    v1 = tmp_path / "demo (1).mp4"
    _make_sample_video(v1, width=320, height=240, seconds=1.0, with_audio=True)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        cfg = AppConfig(port=0)  # ephemeral viewer port for test
        store = EventLogStore()
        ctx = AppContext(cfg, tmp_path / "data", store, loop)
        await ctx.start()
        try:
            v_socks = ctx.viewer_site._server.sockets
            viewer_port = v_socks[0].getsockname()[1]
            admin_port = ctx.admin_port

            async with aiohttp.ClientSession() as sess:
                # Viewer server serves viewer page, never admin APIs
                r_view = await sess.get(f"http://127.0.0.1:{viewer_port}/")
                assert r_view.status == 200
                assert "Watch Together" in await r_view.text()

                r_leak = await sess.get(f"http://127.0.0.1:{viewer_port}/api/bootstrap")
                assert r_leak.status == 404

                # Admin server rejects unauthenticated requests
                r_unauth = await sess.get(f"http://127.0.0.1:{admin_port}/api/bootstrap")
                assert r_unauth.status == 401

                # Authenticated request works and adds media
                hdrs = {"X-Admin-Token": ctx.admin_token}
                r_ok = await sess.get(f"http://127.0.0.1:{admin_port}/api/bootstrap", headers=hdrs)
                assert r_ok.status == 200

                r_add = await sess.post(
                    f"http://127.0.0.1:{admin_port}/api/files/add",
                    headers=hdrs,
                    json={"paths": [str(v1)], "autoplay": True},
                )
                assert r_add.status == 200
                body = await r_add.json()
                assert len(body["added"]) == 1
                assert ctx.broadcaster.path == str(v1.resolve())
        finally:
            await ctx.stop()

    asyncio.run(_run())
