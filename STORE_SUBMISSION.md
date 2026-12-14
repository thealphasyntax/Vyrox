# Microsoft Store Deployment Guide — Watch Together

Watch Together (**VYROX**) builds as an x64 **MSIX Desktop Bridge** package (`dist\VYROX_x64.msix`) ready for **Microsoft Partner Center**.

---

## 1. Prerequisites

1. A [Microsoft Partner Center](https://partner.microsoft.com/dashboard) developer account with **Watch Together** reserved under **Apps and games**.
2. From Partner Center &rarr; **Product Identity**, copy your assigned:
   - **Package/Identity/Name** (e.g. `12345YourPublisher.WatchTogether`)
   - **Package/Identity/Publisher** (e.g. `CN=XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX`)
   - **Package/Properties/PublisherDisplayName**
3. Windows 10/11 SDK (`10.0.19041.0` or newer, providing `makeappx.exe`, `makepri.exe`, `signtool.exe`).

---

## 2. Build the Microsoft Store `.msix` Package

Run from PowerShell in the project root:

```powershell
.\build_msix.ps1 `
  -PackageName "YOUR_PARTNER_CENTER_PACKAGE_NAME" `
  -Publisher "CN=YOUR_PARTNER_CENTER_PUBLISHER_GUID" `
  -PublisherDisplayName "Your Publisher Name" `
  -Version "1.0.0.0"
```

Pass `-SkipPyInstaller` if `dist\VYROX\VYROX.exe` is already built and up to date.

Output:
- `dist\VYROX_x64.msix` — unsigned MSIX ready to upload directly to Microsoft Partner Center (Microsoft re-signs all Store submissions during ingestion).

For local enterprise or side-load distribution with your own code-signing certificate:

```powershell
.\build_msix.ps1 -Publisher "CN=YourCertSubject" -CertPfx "C:\path\to\cert.pfx" -CertPassword "secret"
```

---

## 3. Store Policy & Manifest Highlights

- **Runtime Store Adaptation ([winutils.py](file:///f:/Video%20Streamer/winutils.py))**: When `GetCurrentPackageFamilyName` reports an active MSIX container:
  - No UAC `.cmd` firewall elevation is triggered (`fix_firewall_elevated` opens Windows Firewall settings cleanly instead).
  - No `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` registry keys are written inside `WindowsApps`; startup uses the Store-compliant `<uap5:StartupTask TaskId="WatchTogetherStartup">` contract via Windows Runtime.
  - All user configuration, thumbnails, WebView2 storage, and logs are stored in `%APPDATA%\WatchTogether` (virtualized cleanly per package inside `%LOCALAPPDATA%\Packages\...\LocalCache\Roaming`), never inside the read-only package folder.
- **Capabilities Declared**:
  - `internetClientServer` — outbound STUN/remote client streaming + viewer responses.
  - `privateNetworkClientServer` — binding the LAN watch-party HTTP/WebSocket viewer server (`0.0.0.0:8080`) and WebRTC peer connections across local Wi-Fi devices.
  - `runFullTrust` — required for packaged desktop Win32 (`WatchTogether.exe`), PyAV native codecs, and Edge WebView2 Desktop Bridge host.

### Partner Center `runFullTrust` Justification (Copy/Paste)

> Watch Together is a local desktop Win32 video player and LAN watch-party streamer built with Python, PyAV/FFmpeg native media decoding, and Microsoft Edge WebView2. It requires `runFullTrust` to decode user-selected local video files straight from disk, bind an on-demand local WebRTC HTTP/WebSocket server for friends on the same Wi-Fi/LAN, and host an interactive desktop player window and system tray icon.

---

## 4. Local Pre-Submission Checks (WACK)

Before uploading `dist\WatchTogether_x64.msix` to Partner Center:
1. Run the **Windows App Certification Kit (`appcertui.exe`)** from the Windows 10/11 SDK on a signed test build to verify supported API usage, clean manifest schema, PNG logo dimensions, and crisp unplated icons.
2. In Partner Center:
   - Declare **System Requirements**: `Windows 10 version 2004 (Build 19041) or higher`, **Microsoft Edge WebView2 Runtime** (pre-installed on Windows 11 and auto-checked on Windows 10).
   - Provide **Privacy Policy URL**: Watch Together operates 100% locally on your PC and LAN without cloud telemetry, accounts, or analytics.
   - Add Store screenshots from `e2e_v2_player.png`, `e2e_v2_watch_stream.png`, `e2e_v2_fullscreen_subs.png`, and `e2e_v2_mobile_viewer.png`.
