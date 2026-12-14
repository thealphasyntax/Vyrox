"""Windows-specific utilities: firewall, autostart, single-instance lock, clipboard, dialogs."""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from config import APP_NAME, DISPLAY_NAME

logger = logging.getLogger(APP_NAME + ".winutils")

FIREWALL_PROGRAM_RULE = "Watch Together"
FIREWALL_PORT_RULE = "Watch Together TCP"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "WatchTogether"
OPEN_WITH_PROG_ID = "WatchTogether.Media"
OPEN_WITH_CAPABILITIES_PATH = r"Software\WatchTogether\Capabilities"
REGISTERED_APPS_PATH = r"Software\RegisteredApplications"


def get_package_family_name() -> str:
    """Return the MSIX PackageFamilyName when running inside a Store/MSIX package."""
    if os.name != "nt":
        return ""
    import ctypes
    from ctypes import wintypes

    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentPackageFamilyName.argtypes = [
            ctypes.POINTER(wintypes.UINT),
            ctypes.c_wchar_p,
        ]
        kernel32.GetCurrentPackageFamilyName.restype = ctypes.c_long
        length = wintypes.UINT(0)
        rc = kernel32.GetCurrentPackageFamilyName(ctypes.byref(length), None)
        if rc == 122 and length.value > 0:  # ERROR_INSUFFICIENT_BUFFER
            buf = ctypes.create_unicode_buffer(length.value)
            rc2 = kernel32.GetCurrentPackageFamilyName(ctypes.byref(length), buf)
            if rc2 == 0:
                return str(buf.value or "")
    except Exception:
        pass
    return ""


def is_msix_packaged() -> bool:
    """Return True if the app is running inside a Microsoft Store / MSIX container."""
    return bool(get_package_family_name())


def current_program_path() -> str:
    """Return the executable path to allow in Windows Firewall."""
    return str(Path(sys.executable).resolve())


def get_firewall_commands(port: int, program_path: Optional[str] = None) -> list[str]:
    """Return the exact netsh commands for program (UDP/TCP) and inbound TCP port rules."""
    prog = program_path or current_program_path()
    return [
        (
            f'netsh advfirewall firewall add rule name="{FIREWALL_PROGRAM_RULE}" '
            f'dir=in action=allow program="{prog}" enable=yes profile=any'
        ),
        (
            f'netsh advfirewall firewall add rule name="{FIREWALL_PORT_RULE}" '
            f'dir=in action=allow protocol=TCP localport={int(port)} enable=yes profile=any'
        ),
    ]


def _run_netsh(args: list[str]) -> tuple[int, str]:
    if os.name != "nt":
        return 1, "Not running on Windows"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["netsh", *args],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=creationflags,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out
    except Exception as exc:
        return 1, str(exc)


def _read_firewall_rules_winreg() -> Optional[list[dict[str, str]]]:
    """Read Windows Firewall rules directly from registry (locale-independent, no admin required)."""
    if os.name != "nt":
        return None
    import winreg

    reg_path = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules"
    rules: list[dict[str, str]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path, 0, winreg.KEY_READ) as key:
            i = 0
            while True:
                try:
                    _, raw_val, val_type = winreg.EnumValue(key, i)
                    i += 1
                except OSError:
                    break
                if val_type != winreg.REG_SZ or not isinstance(raw_val, str):
                    continue
                parsed: dict[str, str] = {}
                for part in raw_val.split("|"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        parsed[k.strip().lower()] = v.strip()
                if parsed:
                    rules.append(parsed)
        return rules
    except OSError:
        return None


def _rule_status(
    rule_name: str,
    *,
    program_path: Optional[Path] = None,
    port: Optional[int] = None,
) -> tuple[bool, bool]:
    rules = _read_firewall_rules_winreg()
    if rules is not None:
        prog_norm = os.path.normcase(os.path.abspath(str(program_path))) if program_path else ""
        found_inactive = False
        for r in rules:
            r_name = r.get("name", "")
            r_dir = r.get("dir", "").lower()
            r_action = r.get("action", "").lower()
            r_active = r.get("active", "").lower() == "true"
            r_app = os.path.normcase(os.path.abspath(r["app"])) if r.get("app") else ""
            r_proto = r.get("protocol", "")
            r_port = r.get("lport", "")

            name_match = r_name == rule_name
            prog_match = bool(prog_norm and r_app == prog_norm and r_dir == "in")
            port_match = bool(port and r_proto == "6" and r_port == str(port) and r_dir == "in" and name_match)

            if name_match or prog_match:
                if port and name_match and r_port and r_port != str(port):
                    continue
                if r_dir in ("", "in") and r_action == "allow" and r_active:
                    if not port or port_match or not r_port:
                        return True, True
                found_inactive = True
        return (True, False) if found_inactive else (False, False)

    rc, out = _run_netsh(["advfirewall", "firewall", "show", "rule", f"name={rule_name}"])
    if rc != 0 or "No rules match" in out:
        return False, False
    enabled = False
    for line in out.splitlines():
        low = line.strip().lower()
        if low.startswith("enabled:") and "yes" in low:
            enabled = True
            break
    return True, enabled


def check_firewall_status(port: int) -> dict[str, Any]:
    """Check whether inbound Windows Firewall rules exist for the app and port."""
    prog = current_program_path()
    packaged = is_msix_packaged()
    if os.name != "nt":
        return {
            "supported": False,
            "packaged": False,
            "rule_exists": True,
            "rule_enabled": True,
            "port_rule_exists": True,
            "port_rule_enabled": True,
            "ok": True,
            "program": prog,
            "port": int(port),
            "commands": get_firewall_commands(port, prog),
        }

    prog_path = Path(prog)
    prog_exists, prog_enabled = _rule_status(FIREWALL_PROGRAM_RULE, program_path=prog_path)
    port_exists, port_enabled = _rule_status(FIREWALL_PORT_RULE, port=int(port))
    unpacked_ok = prog_exists and prog_enabled and port_exists and port_enabled
    partial = ((prog_exists and prog_enabled) or (port_exists and port_enabled)) and not unpacked_ok
    return {
        "supported": True,
        "packaged": packaged,
        "rule_exists": True if packaged else prog_exists,
        "rule_enabled": True if packaged else prog_enabled,
        "port_rule_exists": True if packaged else port_exists,
        "port_rule_enabled": True if packaged else port_enabled,
        "ok": bool(packaged or unpacked_ok),
        "partial": False if packaged else partial,
        "program": prog,
        "port": int(port),
        "commands": get_firewall_commands(port, prog),
    }


def fix_firewall_elevated(port: int, program_path: Optional[str] = None) -> tuple[bool, str]:
    """Run UAC-elevated netsh commands (or open Firewall settings in Microsoft Store builds)."""
    if os.name != "nt":
        return False, "Windows Firewall is only available on Windows."

    if is_msix_packaged():
        try:
            subprocess.Popen(
                ["control.exe", "firewall.cpl"],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
        return (
            True,
            "Microsoft Store builds manage LAN access via Private Network permissions. Opened Windows Firewall settings.",
        )

    prog = program_path or current_program_path()
    cmds = [
        f'netsh advfirewall firewall delete rule name="{FIREWALL_PROGRAM_RULE}" >nul 2>&1',
        f'netsh advfirewall firewall delete rule name="{FIREWALL_PORT_RULE}" >nul 2>&1',
        *[f"{c} || exit /b 1" for c in get_firewall_commands(port, prog)],
    ]
    fd, bat_path = tempfile.mkstemp(prefix="wt_fw_", suffix=".cmd")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("@echo off\r\n")
            for c in cmds:
                f.write(c + "\r\n")

        import ctypes
        from ctypes import wintypes

        class SHELLEXECUTEINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("fMask", wintypes.ULONG),
                ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR),
                ("lpFile", wintypes.LPCWSTR),
                ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", wintypes.LPCWSTR),
                ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD),
                ("hIcon", wintypes.HANDLE),
                ("hProcess", wintypes.HANDLE),
            ]

        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFO)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        sei = SHELLEXECUTEINFO()
        sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFO)
        sei.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = "runas"
        sei.lpFile = "cmd.exe"
        sei.lpParameters = f'/c "{bat_path}"'
        sei.nShow = 0  # SW_HIDE

        if not shell32.ShellExecuteExW(ctypes.byref(sei)):
            return False, "Elevation was cancelled or denied."

        if sei.hProcess:
            kernel32.WaitForSingleObject(sei.hProcess, 30_000)
            exit_code = wintypes.DWORD(1)
            kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(exit_code))
            kernel32.CloseHandle(sei.hProcess)
            if exit_code.value != 0:
                return False, f"netsh failed with exit code {exit_code.value}."

        st = check_firewall_status(port)
        if st.get("ok"):
            return True, "Windows Firewall rules added."
        return False, "Rules could not be verified after elevation."
    except Exception as exc:
        logger.error("Elevated firewall fix failed: %s", exc, exc_info=True)
        return False, str(exc)
    finally:
        try:
            os.remove(bat_path)
        except OSError:
            pass


# ---------------- Autostart (HKCU Run) ----------------

def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" --minimized'
    exe = Path(sys.executable).resolve()
    pythonw = exe.with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else exe
    entry = Path(__file__).resolve().parent / "server.py"
    return f'"{runner}" "{entry}" --minimized'


def get_autostart() -> bool:
    if os.name != "nt":
        return False
    import winreg

    pfn = get_package_family_name()
    if pfn:
        subkey = rf"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\SystemAppData\{pfn}\WatchTogetherStartup"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
                state, _ = winreg.QueryValueEx(key, "State")
                return int(state) in (2, 4)  # Enabled / EnabledByPolicy
        except OSError:
            return False

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_VALUE_NAME)
            prog = str(current_program_path()).lower()
            return prog in str(val or "").lower()
    except FileNotFoundError:
        return False
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    if os.name != "nt":
        return False
    import winreg

    if is_msix_packaged():
        # Use Windows Runtime StartupTask API in Microsoft Store / MSIX builds
        action_ps = (
            "$t = [Windows.ApplicationModel.StartupTask,Windows.ApplicationModel,ContentType=WindowsRuntime]::GetAsync('WatchTogetherStartup').GetAwaiter().GetResult();"
            + ("$null = $t.RequestEnableAsync().GetAwaiter().GetResult();" if enabled else "$t.Disable();")
        )
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", action_ps],
                capture_output=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return get_autostart() == bool(enabled)
        except Exception as exc:
            logger.warning("Failed updating MSIX StartupTask: %s", exc)
            return False

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, _autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, RUN_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError as exc:
        logger.warning("Failed updating autostart key: %s", exc)
        return False


# ---------------- Explorer "Open With" File Type Registration ----------------

def _notify_shell_associations_changed() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        SHCNE_ASSOCCHANGED = 0x08000000
        SHCNF_IDLIST = 0x0000
        ctypes.windll.shell32.SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None)
    except Exception:
        pass


def ensure_open_with_registration(
    program_path: Optional[str] = None,
    extensions: Optional[list[str]] = None,
) -> bool:
    """
    Register Watch Together in Windows Explorer's right-click "Open with" menu under HKCU
    (never overrides user default players). Skips if MSIX-packaged or already registered all-users
    for this exact executable in HKLM.
    """
    if os.name != "nt" or is_msix_packaged():
        return False
    import winreg
    from media import ALLOWED_MEDIA_EXTS

    prog = str(Path(program_path).resolve()) if program_path else current_program_path()
    exe_name = Path(prog).name or "WatchTogether.exe"
    ext_list = sorted(extensions if extensions is not None else ALLOWED_MEDIA_EXTS)
    expected_cmd = f'"{prog}" "%1"'
    icon_val = f"{prog},0"

    def _matches_cmd(root: Any) -> bool:
        try:
            with winreg.OpenKey(
                root, rf"Software\Classes\{OPEN_WITH_PROG_ID}\shell\open\command", 0, winreg.KEY_READ
            ) as k_cmd:
                cur_cmd, _ = winreg.QueryValueEx(k_cmd, "")
            with winreg.OpenKey(
                root, r"Software\Classes\.mp4\OpenWithProgids", 0, winreg.KEY_READ
            ) as k_ow:
                winreg.QueryValueEx(k_ow, OPEN_WITH_PROG_ID)
            return str(cur_cmd or "").strip().lower() == expected_cmd.lower()
        except OSError:
            return False

    def _has_hkcu_override() -> bool:
        for sub in (
            rf"Software\Classes\{OPEN_WITH_PROG_ID}\shell\open\command",
            rf"Software\Classes\Applications\{exe_name}\shell\open\command",
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_READ):
                    return True
            except OSError:
                pass
        return False

    # Avoid writing duplicate HKCU keys when HKLM Setup registration already matches with no stale HKCU override
    if _matches_cmd(winreg.HKEY_CURRENT_USER):
        return True
    if _matches_cmd(winreg.HKEY_LOCAL_MACHINE) and not _has_hkcu_override():
        return True

    changed = False

    def _set_val(base_path: str, name: str, value: str) -> None:
        nonlocal changed
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base_path) as key:
            try:
                cur, _ = winreg.QueryValueEx(key, name)
                if cur == value:
                    return
            except FileNotFoundError:
                pass
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
            changed = True

    app_base = rf"Software\Classes\Applications\{exe_name}"
    _set_val(app_base, "FriendlyAppName", "Watch Together")
    _set_val(app_base, "ApplicationCompany", "WatchTogether")
    _set_val(rf"{app_base}\DefaultIcon", "", icon_val)
    _set_val(rf"{app_base}\shell\open", "FriendlyAppName", "Watch Together")
    _set_val(rf"{app_base}\shell\open\command", "", expected_cmd)

    prog_base = rf"Software\Classes\{OPEN_WITH_PROG_ID}"
    _set_val(prog_base, "", "Watch Together Media")
    _set_val(prog_base, "FriendlyTypeName", "Watch Together Media")
    _set_val(rf"{prog_base}\DefaultIcon", "", icon_val)
    _set_val(rf"{prog_base}\shell\open", "", "Play / Stream with Watch Together")
    _set_val(rf"{prog_base}\shell\open\command", "", expected_cmd)

    _set_val(OPEN_WITH_CAPABILITIES_PATH, "ApplicationName", "Watch Together")
    _set_val(
        OPEN_WITH_CAPABILITIES_PATH,
        "ApplicationDescription",
        "Play videos and stream them to friends on your Wi-Fi with Watch Together.",
    )
    _set_val(REGISTERED_APPS_PATH, "Watch Together", OPEN_WITH_CAPABILITIES_PATH)
    _set_val(
        rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}",
        "",
        prog,
    )
    _set_val(
        rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}",
        "Path",
        str(Path(prog).parent),
    )

    for ext in ext_list:
        _set_val(rf"{app_base}\SupportedTypes", ext, "")
        _set_val(rf"Software\Classes\{ext}\OpenWithProgids", OPEN_WITH_PROG_ID, "")
        _set_val(rf"{OPEN_WITH_CAPABILITIES_PATH}\FileAssociations", ext, OPEN_WITH_PROG_ID)

    if changed:
        _notify_shell_associations_changed()
    return True


# ---------------- Single Instance Mutex + Focus IPC ----------------

class SingleInstanceGuard:
    """Ensures only one WatchTogether desktop instance runs per user session."""

    def __init__(self, data_dir: Path, mutex_name: str = "Local\\WatchTogether_SingleInstance") -> None:
        self.data_dir = data_dir
        self.mutex_name = mutex_name
        self.lock_file = data_dir / "instance.json"
        self._mutex_handle: Optional[int] = None
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stopping = False
        self._secret = secrets.token_hex(16)
        self._on_focus: Optional[Callable[[list[str]], None]] = None

    def acquire(self, argv: Optional[list[str]] = None) -> bool:
        """
        Try to acquire the single-instance lock.
        If another instance is already running, notify it to focus and return False.
        """
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.windll.kernel32
            kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
            kernel32.CreateMutexW.restype = wintypes.HANDLE
            kernel32.GetLastError.restype = wintypes.DWORD

            handle = kernel32.CreateMutexW(None, False, self.mutex_name)
            err = kernel32.GetLastError()
            if handle and err == 183:  # ERROR_ALREADY_EXISTS
                kernel32.CloseHandle(handle)
                self._notify_existing(argv or [])
                return False
            self._mutex_handle = handle

        return True

    def start_ipc(self, on_focus: Callable[[list[str]], None]) -> None:
        self._on_focus = on_focus
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(5)
            sock.settimeout(0.5)
            self._sock = sock
            port = sock.getsockname()[1]
            self.lock_file.write_text(
                json.dumps({"port": port, "secret": self._secret, "pid": os.getpid()}),
                encoding="utf-8",
            )
            self._thread = threading.Thread(target=self._serve_ipc, name="InstanceIPC", daemon=True)
            self._thread.start()
        except Exception as exc:
            logger.warning("Single-instance IPC listen failed: %s", exc)

    def _serve_ipc(self) -> None:
        while not self._stopping and self._sock is not None:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with conn:
                    conn.settimeout(2.0)
                    raw = conn.recv(8192).decode("utf-8", errors="replace")
                    msg = json.loads(raw)
                    if (
                        isinstance(msg, dict)
                        and secrets.compare_digest(str(msg.get("secret", "")), self._secret)
                        and msg.get("cmd") == "focus"
                        and self._on_focus is not None
                    ):
                        args = [str(a) for a in msg.get("args", []) if isinstance(a, str)]
                        self._on_focus(args)
            except Exception:
                pass

    def _notify_existing(self, args: list[str]) -> None:
        try:
            if not self.lock_file.exists():
                return
            info = json.loads(self.lock_file.read_text(encoding="utf-8"))
            port = int(info["port"])
            secret = str(info["secret"])
            with socket.create_connection(("127.0.0.1", port), timeout=1.5) as s:
                payload = json.dumps({"secret": secret, "cmd": "focus", "args": args})
                s.sendall(payload.encode("utf-8"))
        except Exception:
            pass

    def release(self) -> None:
        self._stopping = True
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self.lock_file.exists():
            try:
                self.lock_file.unlink()
            except OSError:
                pass
        if os.name == "nt" and self._mutex_handle:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            self._mutex_handle = None


# ---------------- Clipboard, Shell Open, Error Dialog ----------------

def copy_to_clipboard(text: str) -> bool:
    """Copy Unicode text to the Windows clipboard safely from any thread."""
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]

    data = (text or "").encode("utf-16-le") + b"\x00\x00"
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h_mem:
            return False
        ptr = kernel32.GlobalLock(h_mem)
        if not ptr:
            kernel32.GlobalFree(h_mem)
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(h_mem)
        if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            kernel32.GlobalFree(h_mem)
            return False
        return True
    finally:
        user32.CloseClipboard()


def open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]


def show_error_dialog(title: str, message: str) -> None:
    """Show a native Windows error dialog (useful in --windowed mode with no console)."""
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, str(message), str(title or DISPLAY_NAME), 0x10)
    else:
        print(f"ERROR [{title}]: {message}", file=sys.stderr)
