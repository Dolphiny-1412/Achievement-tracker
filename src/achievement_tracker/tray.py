"""Pure-stdlib Windows system tray host & per-user Start-with-Windows helper.

Why pure Win32 ``ctypes`` instead of third-party tray packages:
* Zero third-party dependencies — works identically in ``.venv`` and in the
  standalone embedded-Python Portable USB bundle.
* Lets Achievement Tracker run silently next to the Windows clock with no
  console window (via ``pythonw.exe``), exposing a clean right-click menu
  (Open Dashboard, Evaluate Rules, Create Live Backup, Quit).
"""

from __future__ import annotations

import ctypes
import hashlib
import struct
import sys
import webbrowser
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Sequence

STARTUP_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_VALUE_NAME = "AchievementTracker"


def compute_package_fingerprint(
    package_dir: Path | None = None,
    *,
    include_ui: bool = False,
) -> str:
    """Fast deterministic fingerprint of installed package source files for hot-reload detection."""
    root = (package_dir or Path(__file__).resolve().parent).resolve()
    h = hashlib.sha256()
    entries: list[tuple[str, int, int]] = []
    try:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if "__pycache__" in rel:
                continue
            low = rel.lower()
            is_code = low.endswith(".py") or (low.startswith("migrations/") and low.endswith(".sql"))
            is_ui = include_ui and low.startswith("ui/") and low.endswith((".html", ".js", ".css"))
            if not (is_code or is_ui):
                continue
            try:
                st = p.stat()
                entries.append((rel, int(st.st_mtime_ns), int(st.st_size)))
            except OSError:
                continue
    except OSError:
        return "unknown"
    entries.sort()
    for rel, mtime_ns, size in entries:
        h.update(f"{rel}:{mtime_ns}:{size}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def build_restart_tray_args(
    *,
    db_path: Path | None = None,
    port: int = 8765,
    with_connector: bool = False,
    connector_port: int = 8766,
    interval: float = 2.0,
    grace: float = 10.0,
    no_notify: bool = False,
    rules: Path | None = None,
) -> list[str]:
    """Build clean ``-m achievement_tracker tray`` arguments for seamless background self-restart."""
    args: list[str] = ["-m", "achievement_tracker"]
    if db_path is not None:
        args.extend(["--db", str(db_path)])
    args.extend(["tray", "--port", str(port), "--no-browser", "--wait-port"])
    if with_connector:
        args.extend(["--with-connector", "--connector-port", str(connector_port)])
    if interval != 2.0:
        args.extend(["--interval", str(interval)])
    if grace != 10.0:
        args.extend(["--grace", str(grace)])
    if no_notify:
        args.append("--no-notify")
    if rules is not None:
        args.extend(["--rules", str(rules)])
    return args


class TrayError(RuntimeError):
    """System tray or startup integration failed."""


# -- Pure-stdlib 32x32 BGRA .ico generator ------------------------------------


def build_tray_ico_bytes() -> bytes:
    """Build a crisp 32x32 cobalt-and-gold trophy ``.ico`` file in pure Python."""
    w, h = 32, 32
    # Pixel canvas top-down (y=0 top), RGBA tuples.
    px = [[(0, 0, 0, 0) for _ in range(w)] for _ in range(h)]

    bg_top = (37, 99, 235)
    bg_bot = (23, 59, 148)
    border = (96, 165, 250)
    gold = (245, 197, 66)
    gold_hi = (254, 230, 138)

    for y in range(h):
        t = y / (h - 1)
        r = int(bg_top[0] + (bg_bot[0] - bg_top[0]) * t)
        g = int(bg_top[1] + (bg_bot[1] - bg_top[1]) * t)
        b = int(bg_top[2] + (bg_bot[2] - bg_top[2]) * t)
        for x in range(w):
            # Rounded square mask (radius ~6)
            dx = max(0, 5 - x, x - (w - 6))
            dy = max(0, 5 - y, y - (h - 6))
            if dx * dx + dy * dy <= 28:
                is_edge = dx * dx + dy * dy >= 18 or x in (1, w - 2) or y in (1, h - 2)
                c = border if is_edge else (r, g, b)
                px[y][x] = (c[0], c[1], c[2], 255)

    # Simple centered trophy cup silhouette
    def _rect(x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int]) -> None:
        for yy in range(y0, y1):
            for xx in range(x0, x1):
                if 0 <= xx < w and 0 <= yy < h:
                    px[yy][xx] = (color[0], color[1], color[2], 255)

    _rect(10, 7, 22, 16, gold)       # cup body
    _rect(12, 8, 15, 14, gold_hi)    # subtle highlight
    _rect(12, 16, 20, 19, gold)      # cup taper
    _rect(14, 19, 18, 23, gold)      # stem
    _rect(11, 23, 21, 26, gold)      # base
    # Handles
    _rect(7, 9, 10, 11, gold)
    _rect(7, 11, 9, 14, gold)
    _rect(7, 14, 10, 15, gold)
    _rect(22, 9, 25, 11, gold)
    _rect(23, 11, 25, 14, gold)
    _rect(22, 14, 25, 15, gold)

    # DIB pixels are stored bottom-up in BGRA order.
    xor_buf = bytearray()
    for y in range(h - 1, -1, -1):
        for x in range(w):
            r, g, b, a = px[y][x]
            xor_buf.extend((b, g, r, a))
    # 1-bit AND mask (32 bits = 4 bytes per row, 0 = opaque)
    and_buf = bytes(w // 8 * h)

    # BITMAPINFOHEADER (40 bytes): height is doubled (XOR + AND masks)
    bih = struct.pack(
        "<IIIHHIIIIII",
        40,
        w,
        h * 2,
        1,
        32,
        0,
        len(xor_buf) + len(and_buf),
        0,
        0,
        0,
        0,
    )
    image_data = bih + bytes(xor_buf) + and_buf
    # ICONDIR (6 bytes) + ICONDIRENTRY (16 bytes)
    icondir = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(image_data), 22)
    return icondir + entry + image_data


def write_tray_icon(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = build_tray_ico_bytes()
    if not path.is_file() or path.stat().st_size != len(data):
        path.write_bytes(data)
    return path


# -- Start with Windows (HKCU Run key, user-scope only) -----------------------


def build_startup_command(
    *,
    python_exe: Path | None = None,
    port: int = 8765,
    db_path: Path | None = None,
) -> str:
    """Build the command line stored in HKCU\\...\\Run using native ``AchievementTracker.exe`` or ``pythonw.exe``."""
    exe = (python_exe or Path(sys.executable)).resolve()
    if python_exe is None and db_path is None:
        native_launcher = exe.parent.parent / "AchievementTracker.exe"
        if native_launcher.is_file():
            cmd = f'"{native_launcher}" --tray'
            if port != 8765:
                cmd += f" --port {port}"
            return cmd
    pythonw = exe.with_name("pythonw.exe")
    launcher = pythonw if pythonw.is_file() else exe
    parts = [f'"{launcher}"', "-m", "achievement_tracker"]
    if db_path is not None:
        parts.extend(["--db", f'"{db_path.resolve()}"'])
    parts.extend(["tray", "--port", str(port), "--no-browser"])
    return " ".join(parts)


def get_windows_startup(
    *, reg_path: str = STARTUP_REG_PATH, value_name: str = STARTUP_VALUE_NAME
) -> str | None:
    """Return the configured startup command if enabled, else ``None``."""
    if sys.platform != "win32":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return str(val) if val else None
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TrayError(f"could not read Windows startup registry: {exc}") from exc


def set_windows_startup(
    enabled: bool,
    *,
    command: str | None = None,
    reg_path: str = STARTUP_REG_PATH,
    value_name: str = STARTUP_VALUE_NAME,
) -> str | None:
    """Enable or disable per-user Windows login startup via ``HKCU\\...\\Run``."""
    if sys.platform != "win32":
        raise TrayError("Start-with-Windows is only supported on Windows")
    import winreg

    if enabled:
        cmd = command or build_startup_command()
        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, cmd)
        except OSError as exc:
            raise TrayError(f"could not enable Windows startup: {exc}") from exc
        return cmd

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, value_name)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TrayError(f"could not disable Windows startup: {exc}") from exc
    return None


# -- Win32 System Tray Message Loop -------------------------------------------


def run_windows_tray(
    *,
    dashboard_url: str,
    icon_path: Path,
    on_evaluate: Callable[[], str] | None = None,
    on_backup: Callable[[], str],
    on_quit: Callable[[], None],
    on_restart: Callable[[], None] | None = None,
    on_wake: Callable[[], None] | None = None,
    data_dir: Path | None = None,
    controller: dict[str, Callable[[], None]] | None = None,
    tooltip: str = "Achievement Tracker",
) -> None:
    """Run a native Win32 system tray icon until the user clicks Quit or restarts."""
    if sys.platform != "win32":
        raise TrayError("Windows system tray is only supported on Windows")

    write_tray_icon(icon_path)

    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32

    WM_DESTROY = 0x0002
    WM_COMMAND = 0x0111
    WM_POWERBROADCAST = 0x0218
    PBT_APMRESUMESUSPEND = 0x0007
    PBT_APMRESUMEAUTOMATIC = 0x0012
    WM_USER = 0x0400
    WM_TRAYICON = WM_USER + 20
    WM_APP_RESTART = WM_USER + 21
    WM_APP_QUIT = WM_USER + 22
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205

    NIM_ADD = 0x00000000
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004

    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    MF_STRING = 0x0000
    MF_SEPARATOR = 0x0800
    TPM_LEFTALIGN = 0x0000
    TPM_BOTTOMALIGN = 0x0020
    TPM_RIGHTBUTTON = 0x0002

    ID_OPEN = 1001
    ID_RESTART = 1005
    ID_BACKUP = 1003
    ID_QUIT = 1004

    WM_TASKBARCREATED = int(user32.RegisterWindowMessageW("TaskbarCreated"))
    restart_requested = [False]

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t

    resolved_data_dir = data_dir or icon_path.parent
    nid_holder: list[NOTIFYICONDATAW | None] = [None]

    def _show_menu(hwnd: int) -> None:
        menu = user32.CreatePopupMenu()
        try:
            user32.AppendMenuW(menu, MF_STRING, ID_OPEN, "Open Achievement Tracker")
            if on_restart is not None:
                user32.AppendMenuW(menu, MF_STRING, ID_RESTART, "Restart Tracker")
            user32.AppendMenuW(menu, MF_STRING, ID_BACKUP, "Create Live Backup")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, ID_QUIT, "Quit")
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            user32.TrackPopupMenu(
                menu, TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None
            )
            user32.PostMessageW(hwnd, 0, 0, 0)
        finally:
            user32.DestroyMenu(menu)

    def _open_dash() -> None:
        from .browser_auth import open_dashboard_window
        from .settings import load_user_settings

        want_app = load_user_settings(resolved_data_dir).launch_mode == "app"
        open_dashboard_window(dashboard_url, app_window=want_app)

    def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if WM_TASKBARCREATED and msg == WM_TASKBARCREATED:
            if nid_holder[0] is not None:
                shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid_holder[0]))
            return 0
        if msg == WM_POWERBROADCAST:
            if wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND) and on_wake is not None:
                try:
                    on_wake()
                except Exception:
                    pass
            return 1
        if msg == WM_APP_RESTART:
            restart_requested[0] = True
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_APP_QUIT:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_TRAYICON:
            event = lparam & 0xFFFF
            if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                _open_dash()
                return 0
            if event == WM_RBUTTONUP:
                _show_menu(hwnd)
                return 0
        elif msg == WM_COMMAND:
            cmd = wparam & 0xFFFF
            if cmd == ID_OPEN:
                _open_dash()
            elif cmd == ID_RESTART:
                restart_requested[0] = True
                user32.DestroyWindow(hwnd)
            elif cmd == ID_BACKUP:
                try:
                    on_backup()
                except Exception:
                    pass
            elif cmd == ID_QUIT:
                user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    wnd_proc_ref = WNDPROC(_wnd_proc)
    hinst = kernel32.GetModuleHandleW(None)
    class_name = "AchievementTrackerTrayWindow"

    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = wnd_proc_ref
    wc.hInstance = hinst
    wc.lpszClassName = class_name
    user32.RegisterClassExW(ctypes.byref(wc))

    hwnd = user32.CreateWindowExW(
        0, class_name, "AchievementTrackerTray", 0, 0, 0, 0, 0, None, None, hinst, None
    )
    if not hwnd:
        raise TrayError("could not create hidden tray window")

    hicon = user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
    nid.uCallbackMessage = WM_TRAYICON
    nid.hIcon = hicon
    nid.szTip = tooltip[:127]
    nid_holder[0] = nid

    if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
        user32.DestroyWindow(hwnd)
        raise TrayError("Shell_NotifyIconW(NIM_ADD) failed")

    if controller is not None:
        controller["request_restart"] = lambda: user32.PostMessageW(hwnd, WM_APP_RESTART, 0, 0)
        controller["request_quit"] = lambda: user32.PostMessageW(hwnd, WM_APP_QUIT, 0, 0)

    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        if hicon:
            user32.DestroyIcon(hicon)
        on_quit()
        if restart_requested[0] and on_restart is not None:
            on_restart()
