"""Tests for Microsoft Store / MSIX readiness, assets, manifest, presets, and packaged runtime behavior."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock

from PIL import Image

from config import QUALITY_PRESETS
from media import AUDIO_MEDIA_EXTS, VIDEO_MEDIA_EXTS
from store_msix.generate_store_assets import generate_assets, sync_app_icons
import server
import winutils


def test_msix_store_asset_generator_creates_all_required_sizes(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    out = tmp_path / "Assets"
    files = generate_assets(root / "assets" / "icon.png", out)
    assert len(files) >= 30

    expected_dims = {
        "StoreLogo.png": (50, 50),
        "StoreLogo.scale-200.png": (100, 100),
        "Square44x44Logo.png": (44, 44),
        "Square44x44Logo.targetsize-48_altform-unplated.png": (48, 48),
        "Square44x44Logo.targetsize-256_altform-unplated.png": (256, 256),
        "Square150x150Logo.png": (150, 150),
        "Square150x150Logo.scale-200.png": (300, 300),
        "Wide310x150Logo.png": (310, 150),
        "Wide310x150Logo.scale-200.png": (620, 300),
        "Square310x310Logo.png": (310, 310),
        "SplashScreen.png": (620, 300),
    }
    for fname, dims in expected_dims.items():
        p = out / fname
        assert p.is_file(), f"Missing {fname}"
        with Image.open(p) as im:
            assert im.size == dims
            assert im.mode == "RGBA"

    # Also verify multi-resolution ICO & web UI logos sync cleanly
    fake_proj = tmp_path / "proj"
    (fake_proj / "assets").mkdir(parents=True)
    synced = sync_app_icons(root / "assets" / "icon.png", fake_proj)
    assert synced["ico"].is_file()
    with Image.open(synced["ico"]) as ico_im:
        sizes = ico_im.info.get("sizes") or set()
        assert {(16, 16), (32, 32), (48, 48), (256, 256)}.issubset(sizes)
    with Image.open(synced["static/admin/logo.png"]) as admin_logo:
        assert admin_logo.size == (96, 96)
    with Image.open(synced["static/viewer/logo.png"]) as view_logo:
        assert view_logo.size == (128, 128)


def test_appx_manifest_template_valid_and_complete() -> None:
    tpl_path = Path(__file__).resolve().parents[1] / "store_msix" / "AppxManifest.template.xml"
    raw = (
        tpl_path.read_text(encoding="utf-8")
        .replace("__APP_DISPLAY_NAME__", "VYROX")
        .replace("__PACKAGE_NAME__", "TestPub.WatchTogether")
        .replace("__PUBLISHER__", "CN=00000000-0000-0000-0000-000000000000")
        .replace("__PUBLISHER_DISPLAY__", "TestPub")
        .replace("__VERSION__", "1.0.0.0")
    )
    root = ET.fromstring(raw)
    xml_str = raw
    assert 'ProcessorArchitecture="x64"' in xml_str
    assert 'EntryPoint="Windows.FullTrustApplication"' in xml_str
    assert 'Name="internetClientServer"' in xml_str
    assert 'Name="privateNetworkClientServer"' in xml_str
    assert 'Name="runFullTrust"' in xml_str
    assert 'TaskId="WatchTogetherStartup"' in xml_str
    for ext in VIDEO_MEDIA_EXTS | AUDIO_MEDIA_EXTS:
        assert f"<uap:FileType>{ext}</uap:FileType>" in xml_str
    assert root.tag.endswith("Package")


def test_msix_packaged_disables_uac_dropper_and_hkcu_run(monkeypatch) -> None:
    monkeypatch.setattr(winutils, "get_package_family_name", lambda: "WatchTogether_12345abcde")
    monkeypatch.setattr(winutils, "_rule_status", lambda *a, **kw: (False, False))

    fw = winutils.check_firewall_status(8080)
    assert fw["packaged"] is True
    assert fw["ok"] is True

    popen_mock = MagicMock()
    monkeypatch.setattr(winutils.subprocess, "Popen", popen_mock)
    ok, msg = winutils.fix_firewall_elevated(8080)
    assert ok is True
    assert "Microsoft Store" in msg
    popen_mock.assert_called_once()
    assert popen_mock.call_args[0][0] == ["control.exe", "firewall.cpl"]

    run_mock = MagicMock()
    monkeypatch.setattr(winutils.subprocess, "run", run_mock)
    monkeypatch.setattr(winutils, "get_autostart", lambda: True)
    assert winutils.set_autostart(True) is True
    run_mock.assert_called_once()
    cmd_args = run_mock.call_args[0][0]
    assert cmd_args[0] == "powershell"
    assert "WatchTogetherStartup" in cmd_args[-1]


def test_parse_args_tolerates_msix_activation_flags_and_presets_match_ui() -> None:
    args = server._parse_args(["--headless", "--port", "9090", "-Embedding", "/Startup"])
    assert args.headless is True
    assert args.port == 9090

    html = (Path(__file__).resolve().parents[1] / "static" / "admin" / "index.html").read_text(encoding="utf-8")
    for preset_key in QUALITY_PRESETS:
        assert f'value="{preset_key}"' in html
