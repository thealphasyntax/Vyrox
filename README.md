# Watch Together (Windows Desktop & LAN WebRTC Streamer)

Watch Together turns your Windows PC into a zero-install watch-party streamer. Open or drag-and-drop any local video file (`.mkv`, `.mp4`, `.avi`, `.mov`, `.webm`, `.ts`, etc.) and share a link or QR code with friends on your LAN/Wi-Fi. Viewers open the link in their phone or PC browser and watch together in sync with WebRTC.

## Features

- **Desktop Video Player First (`▶ My Player`)**: Large cinema video stage with fullscreen mode (`⛶` button, double-click video, or `F`), auto-hiding HUD controls + scaled subtitle overlay, restart to `0:00`, volume/mute slider, audio & subtitle track selectors, native multi-file picker, drag-and-drop real paths (zero copying), Up Next queue, and library thumbnails.
- **Watch a Stream (`📡 Watch a Stream`)**: Join and watch another Watch Together desktop's stream directly inside the same low-latency desktop WebRTC player (enter the Share Link or `IP:port`, optional PIN, nickname, saved recent stream history, live subtitles, fullscreen, chat & reactions, and synced host/open controls).
- **Isolated Servers & Hardened Security**:
  - **Viewer Server** (`0.0.0.0:8080` by default): serves only the mobile-friendly player and `/ws` signaling with strict `Origin` CSWSH validation.
  - **Admin Server** (`127.0.0.1:<random_port>`): exchanges launch token once via `GET /?token=... -> 302 /` into an `HttpOnly; SameSite=Strict` cookie + `X-CSRF-Token` validation (no URL token propagation) and an SSRF-safe `/admin/remote-ws` stream signaling relay.
- **Shared-Clock WebRTC Engine**: Separate audio & video decode threads following one clock, 960-sample 48 kHz Opus audio chunking, SAR-aware scaling, live hot-swapping without viewer reconnect/renegotiation, and live quality tuning.
- **Host Policies**: Switch between `First Joiner`, `Admin Only`, and `Manual`, take/assign host live, or toggle `Let everyone control playback`.
- **Sharing & Diagnostics**: Real LAN IP detection & ranking (filtering loopback, `169.254.x.x`, and virtual adapters), live 5-second adapter monitoring, high-EC QR SVG/PNG export & fullscreen display, optional Room PIN, and one-click UAC Windows Firewall setup.

---

## Running from Source

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python server.py
```

Optional CLI flags:
- `python server.py --headless` — run without the desktop window (prints viewer & admin URLs to console)
- `python server.py --minimized` — start hidden in the system tray
- `python server.py --port 9000` — override the viewer port
- `python server.py "H:\Movies\Video (1080p).mkv"` — queue media immediately on startup

Run unit & integration tests:
```powershell
pytest -v
```

---

## Building `WatchTogether.exe`, Portable `.zip`, and `WatchTogether-Setup.exe`

Prerequisites:
- Python 3.10+ (64-bit)
- [Inno Setup 6](https://jrsoftware.org/isinfo.php) (for `WatchTogether-Setup.exe`)

Run the automated build script:
```powershell
.\build.ps1
```

Outputs in `dist\`:
- `dist\WatchTogether\WatchTogether.exe` — standalone `--onedir` desktop app
- `dist\WatchTogether-Portable.zip` — portable archive (unzip and run anywhere)
- `dist\WatchTogether-Setup.exe` — Windows installer with Start Menu/Desktop shortcuts, optional autostart, WebView2 check, and Windows Firewall rules

## Building for Microsoft Store (`WatchTogether_x64.msix`)

```powershell
.\build_msix.ps1 `
  -PackageName "YOUR_PARTNER_CENTER_PACKAGE_NAME" `
  -Publisher "CN=YOUR_PARTNER_CENTER_PUBLISHER_GUID" `
  -PublisherDisplayName "Your Publisher Name" `
  -Version "1.0.0.0"
```

See [STORE_SUBMISSION.md](STORE_SUBMISSION.md) for Partner Center identity setup, capability disclosures, and Windows App Certification Kit (WACK) steps.

---

## Windows Firewall Instructions

Viewers on phones or other PCs connect over **TCP port 8080** (HTTP + WebSocket) and **dynamic UDP ports** (WebRTC ICE/RTP media). Therefore, a program-based rule is required in addition to the TCP port rule.

Click **Allow in Windows Firewall** in the app's **Share** tab (or let the installer add it), or run from an elevated Command Prompt:

```bat
netsh advfirewall firewall add rule name="Watch Together" dir=in action=allow program="C:\Program Files\WatchTogether\WatchTogether.exe" enable=yes profile=any
netsh advfirewall firewall add rule name="Watch Together TCP" dir=in action=allow protocol=TCP localport=8080 enable=yes profile=any
```

*(When running from source, replace the `program=` path with your `python.exe` path.)*

---

## Windows SmartScreen & Antivirus Notes

- Unsigned PyInstaller executables can trigger a Windows SmartScreen **"Windows protected your PC"** prompt on first launch (`More info -> Run anyway`).
- WatchTogether uses `--onedir` instead of `--onefile` specifically because `--onedir` avoids runtime temp-folder self-extraction, launches much faster, and drastically reduces heuristic antivirus false positives.
- For public distribution, sign `WatchTogether.exe` and `WatchTogether-Setup.exe` with an Authenticode / EV code-signing certificate using `signtool.exe`.

---

## Data & Logs Location

All user data is stored in `%APPDATA%\WatchTogether\`:
- `config.json` — persisted stream, network, host, and window geometry settings
- `library.json` & `recent.json` — scanned folders and recent files
- `thumbs\` — cached PyAV JPEG thumbnails
- `logs\watchtogether.log` — rotating application and worker logs

---

## Known Limitations

- **Per-viewer CPU encoding**: WebRTC peer connections encode video separately per connected viewer (`aiortc`), so high viewer counts on high-resolution presets increase CPU load (default `max_viewers = 12`; configure under People).
- **Text subtitles only**: Embedded text/ASS/SRT/VTT subtitles and `.srt`/`.vtt` sidecars are supported; bitmap subtitle formats (`PGS` / `VobSub`) are not rendered in the web overlay.
- **Native drag-and-drop full paths**: Retrieving real local file paths on drag-and-drop relies on `pywebview`'s WebView2 DOM drop bridge (`File.pywebviewFullPath`). In headless browser mode (or if unavailable), the app gracefully falls back to the native multi-file picker.
