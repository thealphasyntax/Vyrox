# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir --windowed specification for WatchTogether."""

import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

block_cipher = None

datas = [
    ("static", "static"),
    ("assets", "assets"),
]
binaries = []
hiddenimports = [
    "winreg",
    "clr",
    "pythonnet",
    "clr_loader",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "pystray._win32",
    "aiortc.contrib.media",
]

for pkg in (
    "av",
    "aiortc",
    "aioice",
    "pylibsrtp",
    "cryptography",
    "webview",
    "pystray",
    "segno",
    "yt_dlp",
    "clr_loader",
    "pythonnet",
):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

# Ensure av.libs FFmpeg DLLs are bundled explicitly if located adjacent to av
try:
    import av as _av
    _av_libs = Path(_av.__file__).resolve().parent.parent / "av.libs"
    if _av_libs.is_dir():
        for dll in _av_libs.glob("*.dll"):
            binaries.append((str(dll), "av.libs"))
except Exception:
    pass

a = Analysis(
    ["server.py"],
    pathex=[os.path.abspath(".")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "scipy", "pandas", "torch"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="VYROX",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="assets/icon.ico",
    version="version_info.txt",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="VYROX",
)
