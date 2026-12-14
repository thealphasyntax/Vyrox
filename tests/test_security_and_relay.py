"""Tests for strict CSWSH Origin checks, Cookie+CSRF admin auth, SSRF-safe remote stream relay, and robustness fixes."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import aiohttp
import pytest

from admin_api import AppContext, validate_remote_stream_target
from broadcaster import Broadcaster, QueueTrack
from config import AppConfig, EventLogStore
from media import LibraryManager, parse_srt
from room import is_ws_origin_allowed
from tests.test_server_integration import _make_sample_video


def test_ws_origin_strict_validation() -> None:
    assert is_ws_origin_allowed("http://192.168.1.10:8080", "192.168.1.10:8080")
    assert not is_ws_origin_allowed("http://192.168.1.10:9999", "192.168.1.10:8080")
    assert not is_ws_origin_allowed("https://192.168.1.10", "192.168.1.10:8080")  # default 443 != 8080
    assert not is_ws_origin_allowed("http://evil.com", "192.168.1.10:8080")
    assert not is_ws_origin_allowed("null", "192.168.1.10:8080")
    assert is_ws_origin_allowed(None, "192.168.1.10:8080", require_origin=False)
    assert not is_ws_origin_allowed(None, "192.168.1.10:8080", require_origin=True)
    assert is_ws_origin_allowed("http://example.com:80", "example.com", require_origin=True)


def test_validate_remote_stream_target_blocks_ssrf() -> None:
    async def _run() -> None:
        ws_u, org_u, disp = await validate_remote_stream_target("192.168.1.42:8080", blocked_local_port=55555)
        assert ws_u == "ws://192.168.1.42:8080/ws"
        assert org_u == "http://192.168.1.42:8080"
        assert disp == "http://192.168.1.42:8080/"

        ws_default, _, _ = await validate_remote_stream_target("127.0.0.1", blocked_local_port=55555)
        assert ws_default == "ws://127.0.0.1:8080/ws"

        bad_targets = [
            "",
            "ftp://192.168.1.42:8080/",
            "http://user:pass@192.168.1.42:8080/",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/",
            "http://0.0.0.0:8080/",
            "http://127.0.0.1:8080/admin/ws",
            "http://127.0.0.1:55555/",
        ]
        for bad in bad_targets:
            with pytest.raises(ValueError):
                await validate_remote_stream_target(bad, blocked_local_port=55555)

    asyncio.run(_run())


def test_admin_cookie_bootstrap_and_csrf_enforcement(tmp_path: Path) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ctx = AppContext(AppConfig(port=0), tmp_path / "data", EventLogStore(), loop)
        await ctx.start()
        try:
            base = f"http://127.0.0.1:{ctx.admin_port}"
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess:
                # 1. Query token on /api/* without cookie/header must fail (no URL token propagation)
                r_q_api = await sess.get(f"{base}/api/bootstrap?token={ctx.admin_token}")
                assert r_q_api.status == 401

                # 2. Initial handoff GET /?token=... sets HttpOnly Strict cookie and redirects to /
                r_boot = await sess.get(f"{base}/?token={ctx.admin_token}", allow_redirects=False)
                assert r_boot.status == 302
                assert r_boot.headers["Location"] == "/"
                cookie = r_boot.cookies.get("wt_session")
                assert cookie is not None
                assert cookie["httponly"]
                assert cookie["samesite"] == "Strict"

                # 3. Follow redirect cleanly via cookie with no token in URL
                r_html = await sess.get(f"{base}/")
                assert r_html.status == 200

                # 4. GET /api/bootstrap succeeds with cookie and returns csrf_token
                r_bs = await sess.get(f"{base}/api/bootstrap")
                assert r_bs.status == 200
                bs = await r_bs.json()
                csrf = bs["csrf_token"]
                assert csrf

                # 5. Cookie-auth POST WITHOUT X-CSRF-Token is blocked with 403
                r_no_csrf = await sess.post(f"{base}/api/playlist/clear", json={})
                assert r_no_csrf.status == 403

                # 6. Cookie-auth POST WITH valid X-CSRF-Token succeeds
                r_ok = await sess.post(
                    f"{base}/api/playlist/clear",
                    json={},
                    headers={"X-CSRF-Token": csrf},
                )
                assert r_ok.status == 200

                # 7. Native fullscreen API responds gracefully in headless mode
                r_fs = await sess.post(
                    f"{base}/api/window/fullscreen",
                    json={"enabled": True},
                    headers={"X-CSRF-Token": csrf},
                )
                assert r_fs.status == 200
                assert (await r_fs.json())["native"] is False
        finally:
            await ctx.stop()

    asyncio.run(_run())


def test_remote_ws_relay_connects_desktop_client_to_host_room(tmp_path: Path) -> None:
    async def _run() -> None:
        loop = asyncio.get_running_loop()
        host_cfg = AppConfig(port=0, pin_enabled=True, pin_code="5678")
        client_cfg = AppConfig(port=0)

        host_ctx = AppContext(host_cfg, tmp_path / "host_data", EventLogStore(), loop)
        client_ctx = AppContext(client_cfg, tmp_path / "client_data", EventLogStore(), loop)
        await host_ctx.start()
        await client_ctx.start()
        try:
            host_viewer_port = host_ctx.viewer_site._server.sockets[0].getsockname()[1]
            c_base = f"http://127.0.0.1:{client_ctx.admin_port}"

            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess:
                # Bootstrap client cookie session
                r_login = await sess.get(f"{c_base}/?token={client_ctx.admin_token}", allow_redirects=False)
                assert r_login.status == 302

                ws_url = (
                    f"ws://127.0.0.1:{client_ctx.admin_port}/admin/remote-ws"
                    f"?target=127.0.0.1:{host_viewer_port}&name=DesktopViewer&pin=5678"
                )
                async with sess.ws_connect(ws_url, headers={"Origin": c_base}) as ws:
                    msg = await asyncio.wait_for(ws.receive_json(), timeout=5.0)
                    assert msg.get("type") == "state"
                    assert msg.get("mode") == "lobby"
                    assert msg.get("name") == "DesktopViewer"
                    assert msg.get("viewers") == 1

                    # Host room sees the desktop viewer
                    summary = host_ctx.room.admin_summary()
                    assert summary["viewer_count"] == 1
                    assert summary["viewers"][0]["name"] == "DesktopViewer"

                # Recent stream recorded without storing plaintext PIN
                saved = client_ctx.config.recent_streams
                assert len(saved) == 1
                assert f"127.0.0.1:{host_viewer_port}" in saved[0]["url"]
                assert "5678" not in json.dumps(saved)
        finally:
            await client_ctx.stop()
            await host_ctx.stop()

    asyncio.run(_run())


def test_broadcaster_broken_file_emits_fatal_error_and_recovers(tmp_path: Path) -> None:
    good = tmp_path / "valid.mp4"
    _make_sample_video(good, width=320, height=240, seconds=0.8, with_audio=True)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        fatals: list[tuple[str, str]] = []
        bc = Broadcaster(
            loop=loop,
            get_config=lambda: AppConfig(),
            on_fatal_error=lambda where, msg: fatals.append((where, msg)),
        )
        vt = QueueTrack("video", 16)
        bc.tracks["video"].add(vt)
        bc.start()
        try:
            bc.set_active(True)
            bc.load_file(str(tmp_path / "does_not_exist.mkv"), duration=10.0, has_video=True, has_audio=False)
            deadline = loop.time() + 8.0
            while not fatals and loop.time() < deadline:
                await asyncio.sleep(0.1)
            assert fatals, "Expected fatal callback after repeated missing-file errors"
            bc.unload()

            # Worker thread must still be alive and stream a subsequent valid file
            bc.load_file(str(good), duration=0.8, has_video=True, has_audio=True)
            frame = await asyncio.wait_for(vt.recv(), timeout=5.0)
            assert frame.width == 320 and frame.height == 240
        finally:
            vt.stop()
            bc.stop()

    asyncio.run(_run())


def test_subtitle_entities_thumb_prune_and_playlist_remove_advances(tmp_path: Path) -> None:
    cues = parse_srt("1\n00:00:00,000 --> 00:00:02,000\nRock &amp; Roll &quot;Live&quot;\n")
    assert cues[0].text == 'Rock & Roll "Live"'

    lib = LibraryManager(tmp_path / "data")
    old_thumb = lib.thumb_dir / "deadbeef01234567.jpg"
    old_thumb.write_bytes(b"old")
    old_ts = time.time() - (35 * 86400)
    os.utime(old_thumb, (old_ts, old_ts))
    assert lib.prune_old_thumbs(max_age_days=30) == 1
    assert not old_thumb.exists()

    v1 = tmp_path / "a.mp4"
    v2 = tmp_path / "b.mp4"
    v3 = tmp_path / "c.mp4"
    _make_sample_video(v1, width=320, height=240, seconds=0.6, with_audio=False)
    _make_sample_video(v2, width=320, height=240, seconds=0.6, with_audio=False)
    _make_sample_video(v3, width=320, height=240, seconds=0.6, with_audio=False)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ctx = AppContext(AppConfig(port=0), tmp_path / "ctx_data", EventLogStore(), loop)
        await ctx.start()
        try:
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess:
                hdrs = {"X-Admin-Token": ctx.admin_token}
                r_add = await sess.post(
                    f"http://127.0.0.1:{ctx.admin_port}/api/files/add",
                    headers=hdrs,
                    json={"paths": [str(v1), str(v2), str(v3)], "autoplay": False},
                )
                items = (await r_add.json())["added"]
                assert len(items) == 3

                await ctx.play_playlist_item(items[1]["id"])
                assert ctx.playlist.current_id == items[1]["id"]

                r_rm = await sess.post(
                    f"http://127.0.0.1:{ctx.admin_port}/api/playlist/remove",
                    headers=hdrs,
                    json={"id": items[1]["id"]},
                )
                pl = (await r_rm.json())["playlist"]
                # Removing playing index 1 should advance to index 1 (item C), NOT jump back to index 0 (item A)
                assert pl["current_id"] == items[2]["id"]
        finally:
            await ctx.stop()

    asyncio.run(_run())


def test_admin_chat_defaults_endpoints_and_mute_enforcement(tmp_path: Path) -> None:
    assert AppConfig().chat_enabled is True

    async def _recv_until(
        ws: aiohttp.ClientWebSocketResponse,
        expected_type: str,
        pred=None,
        timeout: float = 4.0,
    ) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            left = max(0.05, deadline - asyncio.get_running_loop().time())
            msg = await asyncio.wait_for(ws.receive_json(), timeout=left)
            if msg.get("type") == expected_type and (pred is None or pred(msg)):
                return msg

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ctx = AppContext(AppConfig(port=0), tmp_path / "chat_data", EventLogStore(), loop)
        await ctx.start()
        try:
            viewer_port = ctx.viewer_site._server.sockets[0].getsockname()[1]
            v_origin = f"http://127.0.0.1:{viewer_port}"
            a_base = f"http://127.0.0.1:{ctx.admin_port}"

            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess:
                r_login = await sess.get(f"{a_base}/?token={ctx.admin_token}", allow_redirects=False)
                assert r_login.status == 302
                r_bs = await sess.get(f"{a_base}/api/bootstrap")
                bs0 = await r_bs.json()
                csrf = bs0["csrf_token"]
                assert bs0["room"]["chat_enabled"] is True

                async with (
                    sess.ws_connect(f"ws://127.0.0.1:{ctx.admin_port}/admin/ws", headers={"Origin": a_base}) as admin_ws,
                    sess.ws_connect(f"ws://127.0.0.1:{viewer_port}/ws?name=Alice", headers={"Origin": v_origin}) as viewer_ws,
                ):
                    st_v = await _recv_until(viewer_ws, "state")
                    assert st_v["chat_enabled"] is True
                    await _recv_until(admin_ws, "bootstrap")

                    # Viewer sends chat -> Admin WS & viewer WS both see it & bootstrap records it
                    await viewer_ws.send_json({"type": "chat", "text": "Hello from viewer"})
                    v_echo = await _recv_until(viewer_ws, "chat")
                    assert v_echo["name"] == "Alice"
                    adm_ev = await _recv_until(admin_ws, "chat")
                    assert adm_ev["data"]["name"] == "Alice"
                    assert adm_ev["data"]["text"] == "Hello from viewer"
                    assert isinstance(adm_ev["data"]["is_host"], bool)

                    bs1 = await (await sess.get(f"{a_base}/api/bootstrap")).json()
                    assert any(m.get("text") == "Hello from viewer" for m in bs1["chat_history"])

                    # Admin sends chat -> Viewer & Admin WS both receive HOST-tagged message
                    r_chat = await sess.post(
                        f"{a_base}/api/chat",
                        headers={"X-CSRF-Token": csrf},
                        json={"action": "chat", "name": "Host", "text": "Welcome everyone"},
                    )
                    assert r_chat.status == 200
                    v_msg = await _recv_until(viewer_ws, "chat", lambda m: m.get("name") == "Host")
                    assert v_msg["name"] == "Host"
                    assert v_msg["text"] == "Welcome everyone"
                    assert v_msg["is_host"] is True
                    a_msg = await _recv_until(admin_ws, "chat")
                    assert a_msg["data"]["text"] == "Welcome everyone"
                    assert a_msg["data"]["is_host"] is True

                    # Admin reacts -> both receive reaction
                    r_react = await sess.post(
                        f"{a_base}/api/chat",
                        headers={"X-CSRF-Token": csrf},
                        json={"action": "reaction", "name": "Host", "emoji": "🔥"},
                    )
                    assert r_react.status == 200
                    assert (await _recv_until(viewer_ws, "reaction"))["emoji"] == "🔥"
                    assert (await _recv_until(admin_ws, "reaction"))["data"]["emoji"] == "🔥"

                    # Mute Alice -> chat attempt gets chat_error and is not added to history
                    vid = ctx.room.admin_summary()["viewers"][0]["id"]
                    r_mute = await sess.post(
                        f"{a_base}/api/clients/{vid}/mute",
                        headers={"X-CSRF-Token": csrf},
                        json={},
                    )
                    assert r_mute.status == 200
                    await viewer_ws.send_json({"type": "chat", "text": "Should be muted"})
                    err_msg = await _recv_until(viewer_ws, "chat_error")
                    assert "muted" in err_msg["message"].lower()
                    assert all(m.get("text") != "Should be muted" for m in ctx.room.chat_history)

                    # Clear chat -> broadcasts chat_cleared and empties chat_history
                    r_clr = await sess.post(
                        f"{a_base}/api/chat",
                        headers={"X-CSRF-Token": csrf},
                        json={"action": "clear"},
                    )
                    assert r_clr.status == 200
                    await _recv_until(viewer_ws, "chat_cleared")
                    await _recv_until(admin_ws, "chat_cleared")
                    assert list(ctx.room.chat_history) == []
        finally:
            await ctx.stop()

    asyncio.run(_run())


def test_desktop_shell_session_ending_allows_clean_exit(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from app import DesktopShell

    shell = DesktopShell(AppConfig(minimize_to_tray=True), tmp_path, EventLogStore())
    shell.tray = SimpleNamespace(notify=lambda *_: None)  # type: ignore[assignment]
    # Normal close hides to tray instead of quitting
    assert shell._on_closing() is False
    # Installer / Restart Manager SessionEnding flips _quitting so close proceeds
    shell._on_session_ending()
    assert shell._quitting is True
    assert shell._on_closing() is True


def test_open_with_args_and_registry_helper(tmp_path: Path, monkeypatch) -> None:
    from media import resolve_launch_media_args
    import winutils

    vid = tmp_path / "Show S02 (Ep.01) 1080p.mkv"
    vid.write_bytes(b"0")
    txt = tmp_path / "notes.txt"
    txt.write_bytes(b"0")

    res = resolve_launch_media_args(
        [
            "--minimized",
            "-Embedding",
            str(vid),
            f'"{vid}"',
            vid.as_uri(),
            str(txt),
            str(tmp_path / "missing.mp4"),
        ]
    )
    assert res == [str(vid.resolve())]

    # Verify ensure_open_with_registration skips MSIX and records HKCU keys cleanly in desktop mode
    monkeypatch.setattr(winutils, "is_msix_packaged", lambda: True)
    assert winutils.ensure_open_with_registration(r"C:\Apps\WatchTogether\WatchTogether.exe") is False

    written: list[tuple[str, str, str]] = []

    class _FakeKey:
        def __init__(self, subkey: str) -> None:
            self.subkey = subkey

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    import winreg

    monkeypatch.setattr(winutils, "is_msix_packaged", lambda: False)
    monkeypatch.setattr(winreg, "OpenKey", lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError()))
    monkeypatch.setattr(winreg, "CreateKey", lambda root, sub: _FakeKey(sub))
    monkeypatch.setattr(winreg, "QueryValueEx", lambda key, name: (_ for _ in ()).throw(FileNotFoundError()))
    monkeypatch.setattr(winreg, "SetValueEx", lambda key, name, res, typ, val: written.append((key.subkey, name, val)))
    notified = []
    monkeypatch.setattr(winutils, "_notify_shell_associations_changed", lambda: notified.append(True))

    exe = r"C:\Program Files\WatchTogether\WatchTogether.exe"
    assert winutils.ensure_open_with_registration(exe, extensions=[".mp4", ".mkv"]) is True
    assert notified == [True]
    assert (r"Software\Classes\Applications\WatchTogether.exe\shell\open\command", "", f'"{exe}" "%1"') in written
    assert (r"Software\Classes\.mkv\OpenWithProgids", "WatchTogether.Media", "") in written
    assert (r"Software\Classes\.mp4\OpenWithProgids", "WatchTogether.Media", "") in written
    assert (r"Software\WatchTogether\Capabilities\FileAssociations", ".mkv", "WatchTogether.Media") in written


def test_dialog_folder_emits_open_library_event(tmp_path: Path) -> None:
    vid_dir = tmp_path / "Movies"
    vid_dir.mkdir()
    _make_sample_video(vid_dir / "clip.mp4", width=320, height=240, seconds=0.5, with_audio=False)

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        ctx = AppContext(AppConfig(port=0), tmp_path / "data", EventLogStore(), loop)
        ctx.ui_hooks["open_folder_dialog"] = lambda: str(vid_dir)
        await ctx.start()
        try:
            a_base = f"http://127.0.0.1:{ctx.admin_port}"
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as sess:
                await sess.get(f"{a_base}/?token={ctx.admin_token}", allow_redirects=False)
                csrf = (await (await sess.get(f"{a_base}/api/bootstrap")).json())["csrf_token"]
                async with sess.ws_connect(f"ws://127.0.0.1:{ctx.admin_port}/admin/ws", headers={"Origin": a_base}) as aws:
                    await aws.receive_json()  # bootstrap
                    r = await sess.post(f"{a_base}/api/dialog/folder", headers={"X-CSRF-Token": csrf}, json={})
                    assert r.status == 200
                    body = await r.json()
                    assert body["cancelled"] is False
                    assert body["count"] == 1
                    ev = await asyncio.wait_for(aws.receive_json(), timeout=3.0)
                    assert ev["type"] == "library_updated"
                    assert ev["data"]["open_library"] is True
        finally:
            await ctx.stop()

    asyncio.run(_run())


def test_gpu_probe_encoder_and_cpu_fallback() -> None:
    from fractions import Fraction
    import av
    from aiortc.codecs import h264 as aiortc_h264
    from broadcaster import get_gpu_status, install_gpu_h264_encoder

    assert AppConfig().use_gpu is True

    enabled_flag = [True]
    status = install_gpu_h264_encoder(lambda: enabled_flag[0])
    assert status["encoder"]
    assert status["decoder"]

    enc = aiortc_h264.H264Encoder()
    f = av.VideoFrame(320, 240, "yuv420p")
    f.pts = 0
    f.time_base = Fraction(1, 30)

    # Encode with GPU enabled (uses HW encoder if available, or libx264)
    pkts_gpu, ts_gpu = enc.encode(f, force_keyframe=True)
    assert len(pkts_gpu) >= 1 and ts_gpu == 0

    # Toggle GPU off live -> cleanly switches to libx264 on next frame
    enabled_flag[0] = False
    assert get_gpu_status(False)["encoder"] == "libx264"
    f2 = av.VideoFrame(320, 240, "yuv420p")
    f2.pts = 1
    f2.time_base = Fraction(1, 30)
    pkts_cpu, _ = enc.encode(f2, force_keyframe=True)
    assert len(pkts_cpu) >= 1
    assert getattr(enc, "_wt_enc_name", None) == "libx264"
