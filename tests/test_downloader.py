"""Tests for URL video/audio downloader, PyAV muxing/audio extraction, SSRF validation, and endpoints."""

from __future__ import annotations

import asyncio
from fractions import Fraction
from pathlib import Path

import aiohttp
import av
import pytest

from admin_api import AppContext
from config import AppConfig, EventLogStore
from downloader import (
    DownloadManager,
    DownloadValidationError,
    probe_url_formats,
    pyav_extract_audio,
    pyav_mux_av,
    validate_download_url,
)
from tests.test_server_integration import _make_sample_video


def test_validate_download_url_blocks_ssrf_and_bad_schemes() -> None:
    assert validate_download_url("https://example.com/video.mp4") == "https://example.com/video.mp4"
    assert validate_download_url("example.com/watch?v=1") == "https://example.com/watch?v=1"

    for bad in (
        "",
        "ftp://example.com/file.mp4",
        "file:///C:/Windows/win.ini",
        "http://user:pass@example.com/v.mp4",
        "http://localhost:8080/admin",
        "http://127.0.0.1:5000/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://0.0.0.0:8080/",
    ):
        with pytest.raises(DownloadValidationError):
            validate_download_url(bad)


def test_pyav_mux_av_and_extract_audio(tmp_path: Path) -> None:
    # Create separate video-only MP4 and audio-only M4A to verify lossless PyAV muxing
    v_only = tmp_path / "v_only.mp4"
    a_only = tmp_path / "a_only.m4a"
    muxed = tmp_path / "muxed.mp4"
    mp3_out = tmp_path / "extracted.mp3"

    with av.open(str(v_only), "w") as vc:
        vs = vc.add_stream("libx264", rate=30)
        vs.width, vs.height, vs.pix_fmt = 320, 240, "yuv420p"
        for i in range(15):
            f = av.VideoFrame(320, 240, "yuv420p")
            f.pts = i
            for pkt in vs.encode(f):
                vc.mux(pkt)
        for pkt in vs.encode(None):
            vc.mux(pkt)

    sample_av = tmp_path / "source_av.mp4"
    _make_sample_video(sample_av, width=320, height=240, seconds=0.6, with_audio=True)

    # Extract M4A first, then mux v_only + a_only, then extract MP3
    pyav_extract_audio(sample_av, a_only, codec_name="aac", bitrate=128_000)
    assert a_only.is_file() and a_only.stat().st_size > 0

    pyav_mux_av(v_only, a_only, muxed)
    assert muxed.is_file() and muxed.stat().st_size > 0
    with av.open(str(muxed)) as check_c:
        assert len(check_c.streams.video) == 1
        assert len(check_c.streams.audio) == 1

    pyav_extract_audio(sample_av, mp3_out, codec_name="libmp3lame", bitrate=192_000)
    assert mp3_out.is_file() and mp3_out.stat().st_size > 0
    with av.open(str(mp3_out)) as check_mp3:
        assert len(check_mp3.streams.audio) == 1


def test_probe_url_formats_and_download_api_endpoints(tmp_path: Path, monkeypatch) -> None:
    sample_info = {
        "title": "Demo Nature Clip",
        "duration": 125.0,
        "uploader": "Creator",
        "thumbnail": "https://example.com/thumb.jpg",
        "extractor_key": "Youtube",
        "formats": [
            {"vcodec": "avc1", "acodec": "none", "height": 1080, "fps": 60, "ext": "mp4", "filesize": 50_000_000},
            {"vcodec": "avc1", "acodec": "mp4a", "height": 720, "fps": 30, "ext": "mp4", "filesize": 25_000_000},
            {"vcodec": "avc1", "acodec": "mp4a", "height": 360, "fps": 30, "ext": "mp4", "filesize": 10_000_000},
            {"vcodec": "none", "acodec": "mp4a", "abr": 128, "ext": "m4a", "filesize": 3_000_000},
        ],
    }

    class _FakeYdl:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return sample_info

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _FakeYdl)
    probed = probe_url_formats("https://example.com/watch?v=demo")
    assert probed["title"] == "Demo Nature Clip"
    heights = [q["height"] for q in probed["video_qualities"]]
    assert heights == [0, 1080, 720, 360]
    assert any(q["id"] == "audio_mp3_320" for q in probed["audio_qualities"])
    assert any(q["id"] == "audio_m4a" for q in probed["audio_qualities"])

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ctx = AppContext(AppConfig(port=0), tmp_path / "ctx", EventLogStore(), loop)
        await ctx.start()
        try:
            a_base = f"http://127.0.0.1:{ctx.admin_port}"
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess:
                await sess.get(f"{a_base}/?token={ctx.admin_token}", allow_redirects=False)
                csrf = (await (await sess.get(f"{a_base}/api/bootstrap")).json())["csrf_token"]

                r_probe = await sess.post(
                    f"{a_base}/api/downloads/probe",
                    headers={"X-CSRF-Token": csrf},
                    json={"url": "https://example.com/watch?v=demo"},
                )
                assert r_probe.status == 200
                body = await r_probe.json()
                assert body["title"] == "Demo Nature Clip"

                r_bad = await sess.post(
                    f"{a_base}/api/downloads/probe",
                    headers={"X-CSRF-Token": csrf},
                    json={"url": "http://127.0.0.1:8080/"},
                )
                assert r_bad.status == 400
        finally:
            await ctx.stop()

    asyncio.run(_run())


def test_download_manager_video_and_audio_jobs_serialize_and_complete(tmp_path: Path, monkeypatch) -> None:
    src_clip = tmp_path / "source.mp4"
    _make_sample_video(src_clip, width=320, height=240, seconds=0.6, with_audio=True)

    class _FakeDownloadYdl:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            if download:
                self.download([url])
            return {"title": "My Test Video", "formats": []}

        def download(self, urls):
            out_tpl = self.opts["outtmpl"]
            dest = Path(out_tpl.replace("%(ext)s", "mp4"))
            dest.write_bytes(src_clip.read_bytes())
            for hook in self.opts.get("progress_hooks") or []:
                hook({
                    "status": "downloading",
                    "downloaded_bytes": 512,
                    "total_bytes": 1024,
                    "speed": 1024.0,
                    "eta": 1.0,
                })

    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _FakeDownloadYdl)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        events: list[dict] = []
        done_ev = asyncio.Event()

        async def _on_prog(payload: dict) -> None:
            events.append(payload)
            if payload.get("status") in ("done", "error", "cancelled"):
                done_ev.set()

        dm = DownloadManager(loop=loop, on_progress=_on_prog)
        dl_dir = tmp_path / "downloads"

        # 1. Video download -> to_dict() must never fail on threading.Event lock
        job_v = dm.start_download(
            url="https://example.com/watch?v=1",
            mode="video",
            quality="video_best",
            target_dir=dl_dir,
            title="My Test Video",
        )
        assert job_v.to_dict()["id"] == job_v.id
        await asyncio.wait_for(done_ev.wait(), timeout=5.0)
        assert job_v.status == "done"
        assert Path(job_v.output_path).is_file()

        # 2. Audio MP3 download
        done_ev.clear()
        job_a = dm.start_download(
            url="https://example.com/watch?v=1",
            mode="audio",
            quality="audio_mp3_192",
            target_dir=dl_dir,
            title="My Test Audio",
        )
        await asyncio.wait_for(done_ev.wait(), timeout=5.0)
        assert job_a.status == "done"
        assert Path(job_a.output_path).suffix.lower() == ".mp3"
        assert Path(job_a.output_path).is_file()
        assert len(dm.list_jobs()) == 2

    asyncio.run(_run())


def test_universal_url_html_and_direct_http_fallback(tmp_path: Path, monkeypatch) -> None:
    """When yt-dlp rejects a URL, probe and download fall back to HTML media extraction & direct HTTP."""
    sample_mp4 = tmp_path / "sample_direct.mp4"
    _make_sample_video(sample_mp4)
    mp4_bytes = sample_mp4.read_bytes()

    html_page = (
        '<html><head><title>Awesome Clip</title>'
        '<meta property="og:image" content="/thumb.jpg">'
        '</head><body>'
        '<video controls><source src="/media/clip.mp4" type="video/mp4"></video>'
        '</body></html>'
    ).encode("utf-8")

    class _FailYdl:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            raise RuntimeError("ERROR: Unsupported URL")

        def download(self, urls):
            raise RuntimeError("ERROR: Unsupported URL")

    class _FakeHttpResp:
        def __init__(self, url: str, body: bytes, content_type: str):
            self._url = url
            self._body = body
            self._pos = 0
            self.headers = {
                "Content-Type": content_type,
                "Content-Length": str(len(body)),
            }

        def geturl(self) -> str:
            return self._url

        def read(self, n: int = -1) -> bytes:
            if n < 0:
                chunk = self._body[self._pos :]
                self._pos = len(self._body)
                return chunk
            chunk = self._body[self._pos : self._pos + n]
            self._pos += len(chunk)
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    import urllib.request
    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", _FailYdl)

    def _fake_urlopen(req, timeout=20):
        u = req.full_url if hasattr(req, "full_url") else str(req)
        if u.endswith("/media/clip.mp4"):
            return _FakeHttpResp(u, mp4_bytes, "video/mp4")
        return _FakeHttpResp(u, html_page, "text/html; charset=utf-8")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    probed = probe_url_formats("https://anysite.example/page")
    assert probed["title"] == "Awesome Clip"
    assert probed["url"] == "https://anysite.example/media/clip.mp4"
    assert probed["thumbnail"] == "https://anysite.example/thumb.jpg"

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        done_ev = asyncio.Event()

        async def _on_prog(payload: dict) -> None:
            if payload.get("status") in ("done", "error", "cancelled"):
                done_ev.set()

        dm = DownloadManager(loop=loop, on_progress=_on_prog)
        dl_dir = tmp_path / "dl"

        job_v = dm.start_download(
            url="https://anysite.example/page",
            mode="video",
            quality="video_best",
            target_dir=dl_dir,
        )
        await asyncio.wait_for(done_ev.wait(), timeout=5.0)
        assert job_v.status == "done"
        assert job_v.title == "Awesome Clip"
        assert Path(job_v.output_path).is_file()

        done_ev.clear()
        job_a = dm.start_download(
            url="https://anysite.example/media/clip.mp4",
            mode="audio",
            quality="audio_mp3_320",
            target_dir=dl_dir,
        )
        await asyncio.wait_for(done_ev.wait(), timeout=5.0)
        assert job_a.status == "done"
        assert Path(job_a.output_path).suffix.lower() == ".mp3"
        assert Path(job_a.output_path).is_file()

    asyncio.run(_run())
