"""Low-level Win32 input hooks for intercepting mouse and keyboard events.

Uses WH_KEYBOARD_LL and WH_MOUSE_LL hooks on a dedicated background
thread running a Win32 message pump. F8 toggles capture on/off;
captured events are swallowed so they never reach Chrome, Xbox, etc.
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import ctypes.wintypes as wt
import logging
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any

logger = logging.getLogger(__name__)

# ── Win32 Constants ──────────────────────────────────────────────────────

WH_KEYBOARD_LL: int = 13
WH_MOUSE_LL: int = 14

WM_INPUT: int = 0x00FF
RID_INPUT: int = 0x10000003
RID_HEADER: int = 0x10000005
RIM_TYPEMOUSE: int = 0

RIDEV_INPUTSINK: int = 0x00000100
RIDEV_REMOVE: int = 0x00000001

HID_USAGE_PAGE_GENERIC: int = 0x01
HID_USAGE_GENERIC_MOUSE: int = 0x02

MOUSE_MOVE_RELATIVE: int = 0x00
MOUSE_MOVE_ABSOLUTE: int = 0x01
MOUSE_VIRTUAL_DESKTOP: int = 0x02
MOUSE_ATTRIBUTES_CHANGED: int = 0x04

WM_KEYDOWN: int = 0x0100
WM_KEYUP: int = 0x0101
WM_SYSKEYDOWN: int = 0x0104
WM_SYSKEYUP: int = 0x0105

WM_MOUSEMOVE: int = 0x0200
WM_LBUTTONDOWN: int = 0x0201
WM_LBUTTONUP: int = 0x0202
WM_LBUTTONDBLCLK: int = 0x0203
WM_RBUTTONDOWN: int = 0x0204
WM_RBUTTONUP: int = 0x0205
WM_RBUTTONDBLCLK: int = 0x0206
WM_MBUTTONDOWN: int = 0x0207
WM_MBUTTONUP: int = 0x0208
WM_MBUTTONDBLCLK: int = 0x0209
WM_MOUSEWHEEL: int = 0x020A
WM_XBUTTONDOWN: int = 0x020B
WM_XBUTTONUP: int = 0x020C
WM_XBUTTONDBLCLK: int = 0x020D
WM_MOUSEHWHEEL: int = 0x020E

WM_QUIT: int = 0x0012
VK_BACK: int = 0x08
VK_TAB: int = 0x09
VK_RETURN: int = 0x0D
VK_ESCAPE: int = 0x1B
VK_SPACE: int = 0x20
VK_OEM_3: int = 0xC0
VK_F6: int = 0x75
VK_F7: int = 0x76
VK_F8: int = 0x77
VK_F9: int = 0x78
VK_F10: int = 0x79
VK_F11: int = 0x7A
VK_LWIN: int = 0x5B
VK_RWIN: int = 0x5C
VK_UP: int = 0x26
VK_DOWN: int = 0x28
VK_CONTROL: int = 0x11
VK_LCONTROL: int = 0xA2
VK_RCONTROL: int = 0xA3

VK_OEM_COMMA: int = 0xBC
VK_OEM_MINUS: int = 0xBD
VK_OEM_PERIOD: int = 0xBE
VK_OEM_7: int = 0xDE

OSK_KEY_MAP: dict[int, str] = {
    VK_SPACE: " ",
    VK_BACK: "\b",
    VK_RETURN: "\r",
    VK_OEM_COMMA: ",",
    VK_OEM_PERIOD: ".",
    VK_OEM_MINUS: "-",
    VK_OEM_7: "'",
}
for _c in range(ord("0"), ord("9") + 1):
    OSK_KEY_MAP[_c] = chr(_c)
for _c in range(ord("A"), ord("Z") + 1):
    OSK_KEY_MAP[_c] = chr(_c).lower()

DEFAULT_PASSTHROUGH_KEYS: frozenset[int] = frozenset({VK_LWIN, VK_RWIN, VK_F11})

TERMINAL_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "windowsterminal.exe",
        "openconsole.exe",
        "conhost.exe",
        "powershell.exe",
        "pwsh.exe",
        "cmd.exe",
        "python.exe",
        "code.exe",
        "devenv.exe",
    }
)

BROWSER_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "brave.exe",
    }
)

DEFAULT_TARGET_PROCESSES: frozenset[str] = frozenset(
    {
        "chrome.exe",
        "msedge.exe",
        "brave.exe",
        "firefox.exe",
        "xboxpcapp.exe",
    }
)

LLMHF_INJECTED: int = 0x01
LLMHF_LOWER_IL_INJECTED: int = 0x02
LLMHF_INJECTED_MASK: int = LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED

LLKHF_EXTENDED: int = 0x01
LLKHF_LOWER_IL_INJECTED: int = 0x02
LLKHF_INJECTED: int = 0x10
LLKHF_ALTDOWN: int = 0x20
LLKHF_UP: int = 0x80
LLKHF_INJECTED_MASK: int = LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED

XBUTTON1: int = 0x0001
XBUTTON2: int = 0x0002

CTRL_C_EVENT: int = 0
CTRL_BREAK_EVENT: int = 1
CTRL_CLOSE_EVENT: int = 2
CTRL_LOGOFF_EVENT: int = 5
CTRL_SHUTDOWN_EVENT: int = 6

SM_CXSCREEN: int = 0
SM_CYSCREEN: int = 1
SM_XVIRTUALSCREEN: int = 76
SM_YVIRTUALSCREEN: int = 77
SM_CXVIRTUALSCREEN: int = 78
SM_CYVIRTUALSCREEN: int = 79

_KEY_DOWN_MSGS: frozenset[int] = frozenset({WM_KEYDOWN, WM_SYSKEYDOWN})
_KEY_UP_MSGS: frozenset[int] = frozenset({WM_KEYUP, WM_SYSKEYUP})

_BTN_DOWN_MAP: dict[int, str] = {
    WM_LBUTTONDOWN: "left",
    WM_LBUTTONDBLCLK: "left",
    WM_RBUTTONDOWN: "right",
    WM_RBUTTONDBLCLK: "right",
    WM_MBUTTONDOWN: "middle",
    WM_MBUTTONDBLCLK: "middle",
}
_BTN_UP_MAP: dict[int, str] = {
    WM_LBUTTONUP: "left",
    WM_RBUTTONUP: "right",
    WM_MBUTTONUP: "middle",
}

# ── Win32 Type Aliases ───────────────────────────────────────────────────

if ctypes.sizeof(ctypes.c_void_p) == 8:
    ULONG_PTR: type[ctypes.c_uint64] = ctypes.c_uint64
    LRESULT: type[ctypes.c_int64] = ctypes.c_int64
else:
    ULONG_PTR: type[ctypes.c_uint32] = ctypes.c_uint32  # type: ignore[no-redef]
    LRESULT: type[ctypes.c_int32] = ctypes.c_int32  # type: ignore[no-redef]

# LRESULT CALLBACK LowLevelProc(int nCode, WPARAM wParam, LPARAM lParam)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

# LRESULT CALLBACK WndProc(HWND hwnd, UINT uMsg, WPARAM wParam, LPARAM lParam)
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

# BOOL WINAPI HandlerRoutine(DWORD dwCtrlType)
PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(wt.BOOL, wt.DWORD)

# ── Win32 Structures ────────────────────────────────────────────────────


class KBDLLHOOKSTRUCT(ctypes.Structure):
    """Win32 KBDLLHOOKSTRUCT for WH_KEYBOARD_LL."""

    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    """Win32 MSLLHOOKSTRUCT for WH_MOUSE_LL."""

    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    """Win32 RAWINPUTDEVICE structure."""

    _fields_ = [
        ("usUsagePage", wt.USHORT),
        ("usUsage", wt.USHORT),
        ("dwFlags", wt.DWORD),
        ("hwndTarget", wt.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    """Win32 RAWINPUTHEADER structure."""

    _fields_ = [
        ("dwType", wt.DWORD),
        ("dwSize", wt.DWORD),
        ("hDevice", wt.HANDLE),
        ("wParam", wt.WPARAM),
    ]


class RAWMOUSE(ctypes.Structure):
    """Win32 RAWMOUSE structure."""

    class _DUMMYUNIONNAME(ctypes.Union):
        class _DUMMYSTRUCTNAME(ctypes.Structure):
            _fields_ = [
                ("usButtonFlags", wt.USHORT),
                ("usButtonData", wt.USHORT),
            ]

        _fields_ = [
            ("ulButtons", wt.ULONG),
            ("_struct", _DUMMYSTRUCTNAME),
        ]
        _anonymous_ = ("_struct",)

    _fields_ = [
        ("usFlags", wt.USHORT),
        ("_union", _DUMMYUNIONNAME),
        ("ulRawButtons", wt.ULONG),
        ("lLastX", ctypes.c_long),
        ("lLastY", ctypes.c_long),
        ("ulExtraInformation", wt.ULONG),
    ]
    _anonymous_ = ("_union",)


class RAWINPUT(ctypes.Structure):
    """Win32 RAWINPUT structure."""

    class _DUMMYUNIONNAME(ctypes.Union):
        _fields_ = [
            ("mouse", RAWMOUSE),
        ]

    _fields_ = [
        ("header", RAWINPUTHEADER),
        ("data", _DUMMYUNIONNAME),
    ]


class WNDCLASSEXW(ctypes.Structure):
    """Win32 WNDCLASSEXW structure."""

    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


# Validate structural alignment and field offsets per Win32 ABI specifications
if ctypes.sizeof(ctypes.c_void_p) == 8:
    assert ctypes.sizeof(KBDLLHOOKSTRUCT) == 24, "KBDLLHOOKSTRUCT size mismatch"
    assert ctypes.sizeof(MSLLHOOKSTRUCT) == 32, "MSLLHOOKSTRUCT size mismatch"
    assert KBDLLHOOKSTRUCT.dwExtraInfo.offset == 16, "KBDLLHOOKSTRUCT dwExtraInfo offset mismatch"
    assert MSLLHOOKSTRUCT.dwExtraInfo.offset == 24, "MSLLHOOKSTRUCT dwExtraInfo offset mismatch"
    assert ctypes.sizeof(RAWINPUTHEADER) == 24, "RAWINPUTHEADER size mismatch"
    assert ctypes.sizeof(RAWMOUSE) == 24, "RAWMOUSE size mismatch"
    assert ctypes.sizeof(RAWINPUT) == 48, "RAWINPUT size mismatch"
    assert RAWMOUSE.lLastX.offset == 12, "RAWMOUSE lLastX offset mismatch"
    assert RAWMOUSE.lLastY.offset == 16, "RAWMOUSE lLastY offset mismatch"
else:
    assert ctypes.sizeof(KBDLLHOOKSTRUCT) == 20, "KBDLLHOOKSTRUCT size mismatch"
    assert ctypes.sizeof(MSLLHOOKSTRUCT) == 24, "MSLLHOOKSTRUCT size mismatch"
    assert KBDLLHOOKSTRUCT.dwExtraInfo.offset == 16, "KBDLLHOOKSTRUCT dwExtraInfo offset mismatch"
    assert MSLLHOOKSTRUCT.dwExtraInfo.offset == 20, "MSLLHOOKSTRUCT dwExtraInfo offset mismatch"
    assert ctypes.sizeof(RAWINPUTHEADER) == 16, "RAWINPUTHEADER size mismatch"
    assert ctypes.sizeof(RAWMOUSE) == 24, "RAWMOUSE size mismatch"
    assert ctypes.sizeof(RAWINPUT) == 40, "RAWINPUT size mismatch"
    assert RAWMOUSE.lLastX.offset == 12, "RAWMOUSE lLastX offset mismatch"
    assert RAWMOUSE.lLastY.offset == 16, "RAWMOUSE lLastY offset mismatch"


# ── Win32 Function Prototypes ───────────────────────────────────────────

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32

_user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int,
    HOOKPROC,
    wt.HINSTANCE,
    wt.DWORD,
]
_user32.SetWindowsHookExW.restype = ctypes.c_void_p  # HHOOK

_user32.CallNextHookEx.argtypes = [
    ctypes.c_void_p,
    ctypes.c_int,
    wt.WPARAM,
    wt.LPARAM,
]
_user32.CallNextHookEx.restype = LRESULT

_user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
_user32.UnhookWindowsHookEx.restype = wt.BOOL

_user32.GetMessageW.argtypes = [
    ctypes.POINTER(wt.MSG),
    wt.HWND,
    wt.UINT,
    wt.UINT,
]
_user32.GetMessageW.restype = ctypes.c_int  # -1 error, 0 WM_QUIT, >0 ok

_user32.PeekMessageW.argtypes = [
    ctypes.POINTER(wt.MSG),
    wt.HWND,
    wt.UINT,
    wt.UINT,
    wt.UINT,
]
_user32.PeekMessageW.restype = wt.BOOL

_user32.PostThreadMessageW.argtypes = [
    wt.DWORD,
    wt.UINT,
    wt.WPARAM,
    wt.LPARAM,
]
_user32.PostThreadMessageW.restype = wt.BOOL

_user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
_user32.TranslateMessage.restype = wt.BOOL

_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
_user32.DispatchMessageW.restype = LRESULT

_user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_user32.DefWindowProcW.restype = LRESULT

_user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
_user32.RegisterClassExW.restype = wt.ATOM

_user32.CreateWindowExW.argtypes = [
    wt.DWORD,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.HWND,
    wt.HMENU,
    wt.HINSTANCE,
    wt.LPVOID,
]
_user32.CreateWindowExW.restype = wt.HWND

_user32.DestroyWindow.argtypes = [wt.HWND]
_user32.DestroyWindow.restype = wt.BOOL

_user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
_user32.UnregisterClassW.restype = wt.BOOL

_user32.RegisterRawInputDevices.argtypes = [
    ctypes.POINTER(RAWINPUTDEVICE),
    wt.UINT,
    wt.UINT,
]
_user32.RegisterRawInputDevices.restype = wt.BOOL

_user32.GetRawInputData.argtypes = [
    ctypes.c_void_p,
    wt.UINT,
    ctypes.c_void_p,
    ctypes.POINTER(wt.UINT),
    wt.UINT,
]
_user32.GetRawInputData.restype = wt.UINT

_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_user32.SetCursorPos.restype = wt.BOOL

_user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
_user32.GetCursorPos.restype = wt.BOOL

_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int

_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wt.DWORD

_kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wt.HMODULE

_kernel32.SetConsoleCtrlHandler.argtypes = [PHANDLER_ROUTINE, wt.BOOL]
_kernel32.SetConsoleCtrlHandler.restype = wt.BOOL

_kernel32.GetLastError.argtypes = []
_kernel32.GetLastError.restype = wt.DWORD

_kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_kernel32.OpenProcess.restype = wt.HANDLE

_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.CloseHandle.restype = wt.BOOL

if hasattr(_kernel32, "QueryFullProcessImageNameW"):
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE,
        wt.DWORD,
        wt.LPWSTR,
        ctypes.POINTER(wt.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wt.BOOL


_PROC_NAME_CACHE: dict[int, tuple[float, str]] = {}
_PROC_CACHE_TTL: float = 5.0
_PROC_CACHE_MAX_SIZE: int = 256


def get_process_image_name(pid: int) -> str:
    """Safely return lowercase image filename for a process ID on Windows with TTL caching."""
    if pid <= 0:
        return ""
    now = time.monotonic()
    cached = _PROC_NAME_CACHE.get(pid)
    if cached is not None and now - cached[0] < _PROC_CACHE_TTL:
        return cached[1]

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        h_proc = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h_proc:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(1024)
            if hasattr(
                _kernel32, "QueryFullProcessImageNameW"
            ) and _kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(size)):
                name = Path(buf.value).name.lower()
                if len(_PROC_NAME_CACHE) >= _PROC_CACHE_MAX_SIZE:
                    expired = [
                        k
                        for k, (ts, _) in _PROC_NAME_CACHE.items()
                        if now - ts >= _PROC_CACHE_TTL
                    ]
                    for k in expired:
                        del _PROC_NAME_CACHE[k]
                    while len(_PROC_NAME_CACHE) >= _PROC_CACHE_MAX_SIZE:
                        oldest_pid = min(
                            _PROC_NAME_CACHE,
                            key=lambda k: _PROC_NAME_CACHE[k][0],
                        )
                        del _PROC_NAME_CACHE[oldest_pid]
                _PROC_NAME_CACHE[pid] = (now, name)
                return name
            return ""
        finally:
            _kernel32.CloseHandle(h_proc)
    except Exception:
        return ""


# ── Multi-Monitor and Cursor Bounds Types ────────────────────────────────


class MONITORINFO(ctypes.Structure):
    """Win32 MONITORINFO structure."""

    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
    ]


_user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
_user32.MonitorFromPoint.restype = ctypes.c_void_p

_user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFO)]
_user32.GetMonitorInfoW.restype = wt.BOOL

_user32.ClipCursor.argtypes = [ctypes.c_void_p]
_user32.ClipCursor.restype = wt.BOOL

_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wt.HWND

_user32.GetWindowTextLengthW.argtypes = [wt.HWND]
_user32.GetWindowTextLengthW.restype = ctypes.c_int

_user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int

_user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
_user32.GetWindowThreadProcessId.restype = wt.DWORD


def get_foreground_window_title() -> str:
    """Safely query and return the title string of the foreground window."""
    try:
        if _user32 is None:
            return ""
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        copied = _user32.GetWindowTextW(hwnd, buf, length + 1)
        if copied > 0:
            return buf.value
        return ""
    except Exception:
        return ""


def _get_screen_center(
    current_pt: tuple[int, int] | None = None,
) -> tuple[int, int, wt.RECT | None]:
    """Calculate center coordinates for the screen or active monitor containing current_pt."""
    try:
        sm_cx = _user32.GetSystemMetrics(SM_CXSCREEN)
        sm_cy = _user32.GetSystemMetrics(SM_CYSCREEN)
        vx = _user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = _user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        vh = _user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        if vw <= 0 or vh <= 0:
            vw = sm_cx if sm_cx > 0 else 1920
            vh = sm_cy if sm_cy > 0 else 1080
            vx, vy = 0, 0

        # In multi-monitor setups (virtual screen exceeds primary monitor or negative origin),
        # query the monitor nearest to current_pt.
        is_multi_monitor = vw > sm_cx or vh > sm_cy or vx < 0 or vy < 0
        if is_multi_monitor and current_pt is not None:
            pt = wt.POINT(current_pt[0], current_pt[1])
            # MONITOR_DEFAULTTONEAREST = 2
            h_mon = _user32.MonitorFromPoint(pt, 2)
            if h_mon:
                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                if _user32.GetMonitorInfoW(h_mon, ctypes.byref(mi)):
                    rc = mi.rcMonitor
                    if (
                        rc.left >= vx
                        and rc.top >= vy
                        and rc.right <= vx + vw
                        and rc.bottom <= vy + vh
                        and rc.right > rc.left
                        and rc.bottom > rc.top
                    ):
                        cx = (rc.left + rc.right) // 2
                        cy = (rc.top + rc.bottom) // 2
                        return (cx, cy, rc)

        # Single monitor or fallback to primary monitor center
        return (sm_cx // 2 if sm_cx > 0 else 960, sm_cy // 2 if sm_cy > 0 else 540, None)
    except Exception:
        return 960, 540, None


# ── DPI Awareness Initialization ─────────────────────────────────────────


def _get_system_directory() -> Path:
    """Resolve the true Windows System32 directory via kernel32 API (CWE-426)."""
    try:
        buf = ctypes.create_unicode_buffer(260)
        _kernel32.GetSystemDirectoryW.argtypes = [wt.LPWSTR, wt.UINT]
        _kernel32.GetSystemDirectoryW.restype = wt.UINT
        n = _kernel32.GetSystemDirectoryW(buf, 260)
        if n > 260:
            buf = ctypes.create_unicode_buffer(n)
            n = _kernel32.GetSystemDirectoryW(buf, n)
        if 0 < n <= len(buf):
            p = Path(buf.value)
            if p.is_dir():
                return p
    except Exception:
        pass
    return Path(r"C:\Windows\System32")


def _enable_per_monitor_dpi_awareness() -> None:
    """Enable Per-Monitor V2 DPI awareness for pixel-accurate cursor geometry."""
    ERROR_ACCESS_DENIED = 5

    # 1. Try SetProcessDpiAwarenessContext (Windows 10 1703+)
    try:
        _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
        if _kernel32.GetLastError() == ERROR_ACCESS_DENIED:
            return  # Already set by application manifest or earlier call

        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE = -3
        if _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-3)):
            return
        if _kernel32.GetLastError() == ERROR_ACCESS_DENIED:
            return
    except (AttributeError, OSError):
        pass

    # 2. Try SetProcessDpiAwareness via shcore (Windows 8.1+)
    LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800
    try:
        try:
            shcore = ctypes.WinDLL("shcore.dll", winmode=LOAD_LIBRARY_SEARCH_SYSTEM32)
        except (TypeError, OSError):
            sys_dir = _get_system_directory()
            shcore = ctypes.WinDLL(str(sys_dir / "shcore.dll"))
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long  # HRESULT
        # PROCESS_PER_MONITOR_DPI_AWARE = 2
        hr = shcore.SetProcessDpiAwareness(2)
        # S_OK = 0, E_ACCESSDENIED = 0x80070005 (-2147024891)
        if hr in (0, -2147024891):
            return
    except (AttributeError, OSError, TypeError):
        pass

    # 3. Fallback to SetProcessDPIAware via user32 (Windows Vista+)
    try:
        _user32.SetProcessDPIAware.argtypes = []
        _user32.SetProcessDPIAware.restype = wt.BOOL
        _user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


# ── InputHooks ───────────────────────────────────────────────────────────


class InputHooks:
    """Low-level Win32 keyboard/mouse hooks with F8 toggle and F9 cycling.

    When *active* (toggled by F8), keyboard and mouse events are recorded
    into thread-safe buffers and swallowed (return 1) to prevent leakage
    to foreground applications. F9 requests are queued atomically for
    safe profile cycling without input contention.
    """

    # ── Construction ─────────────────────────────────────────────────────

    def __init__(
        self,
        *,
        toggle_key: int = VK_F8,
        passthrough_keys: tuple[int, ...] | set[int] | frozenset[int] | None = None,
        on_toggle: Callable[[bool], None] | None = None,
        target_process_allowlist: set[str] | frozenset[str] | tuple[str, ...] | None = None,
        allow_any_window: bool = False,
    ) -> None:
        self._toggle_vk: int = toggle_key & 0xFF
        if passthrough_keys is not None:
            self._passthrough_keys: frozenset[int] = frozenset(k & 0xFF for k in passthrough_keys)
        else:
            self._passthrough_keys = DEFAULT_PASSTHROUGH_KEYS
        self._on_toggle: Callable[[bool], None] | None = on_toggle

        if target_process_allowlist is not None:
            self._target_process_allowlist: frozenset[str] | None = frozenset(
                s.lower() for s in target_process_allowlist
            )
        else:
            self._target_process_allowlist = DEFAULT_TARGET_PROCESSES
        self._allow_any_window: bool = allow_any_window

        # Unified reentrant state lock for atomic state transitions and consumer reads
        self._lock = threading.RLock()
        self._keys_lock = self._lock  # Backwards compatibility alias
        self._mouse_lock = self._lock  # Backwards compatibility alias

        # Capture and toggle states
        self._active: bool = False
        self._f6_held: bool = False
        self._f7_held: bool = False
        self._f8_held: bool = False
        self._f9_held: bool = False
        self._f10_held: bool = False
        self._ctrl_up_held: bool = False
        self._ctrl_down_held: bool = False
        self._sensitivity_steps: int = 0
        self._clutch_held: bool = False
        self._clutch_active: bool = False
        self._monitor_rc: wt.RECT | None = None
        self._wake_requested: bool = False
        self._profile_cycle_requested: bool = False
        self._stick_swap_requested: bool = False
        self._blocked_process: str | None = None
        self._osk_mode: bool = False
        self._osk_epoch: int = 0
        self._osk_queue: list[str] = []

        # Keyboard: set of currently-pressed virtual-key codes
        self._keys_down: set[int] = set()

        # Mouse: accumulated deltas, button states, wheel, recentering
        self._dx: int = 0
        self._dy: int = 0
        self._last_pt: tuple[int, int] | None = None
        self._last_abs_pt: tuple[int, int] | None = None
        self._center_pt: tuple[int, int] | None = None
        self._recenter_threshold: int = 150
        self._lbutton: bool = False
        self._rbutton: bool = False
        self._mbutton: bool = False
        self._xbutton1: bool = False
        self._xbutton2: bool = False
        self._wheel_delta: int = 0
        self._target_hwnd: int = 0
        self._target_pid: int = 0

        # Hook handles (pointer-sized)
        self._kb_hook: int = 0
        self._mouse_hook: int = 0

        # Raw Input window and pinned callback (UI-04)
        self._raw_hwnd: int = 0
        self._raw_class_atom: int = 0
        self._raw_class_name: str = ""
        self._raw_input_registered: bool = False
        self._last_raw_input_time: float = 0.0
        self._raw_wnd_proc_ref: Any = WNDPROC(self._raw_input_wnd_proc)

        # Cached foreground flags & queued hook actions for O(1) LL callbacks
        self._fg_is_browser: bool = False
        self._fg_is_allowed: bool = True
        self._toggle_requested: bool = False
        self._recenter_requested: bool = False
        self._unclip_requested: bool = False
        self._pending_deactivate_notify: bool = False
        self._null_hwnd_streak: int = 0
        self._last_hook_event_time: float = 0.0

        # Asynchronous worker queue and thread for offloading heavy Win32 calls (UI-03)
        self._work_queue: queue.Queue[Callable[[], None] | None] = queue.Queue()
        self._worker_thread: threading.Thread | None = None

        # Dedicated hook / message-pump thread
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._ready = threading.Event()
        self._init_error: Exception | None = None

        # Pinned ctypes callback wrappers to prevent GC while installed
        self._kb_proc_ref: Any = HOOKPROC(self._keyboard_ll_proc)
        self._mouse_proc_ref: Any = HOOKPROC(self._mouse_ll_proc)
        self._console_ctrl_routine: Any = None

        # Reentrant cleanup guard to prevent deadlocks and race conditions
        self._cleanup_lock = threading.RLock()
        self._running: bool = False

        # Stash originals for failsafe restoration
        self._orig_sigint: signal._HANDLER = signal.SIG_DFL
        self._orig_sigterm: signal._HANDLER = signal.SIG_DFL
        self._orig_excepthook = sys.excepthook
        self._orig_threading_excepthook = threading.excepthook

    # ── Properties ───────────────────────────────────────────────────────

    @property
    def active(self) -> bool:
        """Whether input capture is currently active."""
        with self._lock:
            return self._active

    @property
    def is_healthy(self) -> bool:
        """Check if the hook thread is alive and hooks remain installed."""
        with self._cleanup_lock:
            if not self._running:
                return False
            return bool(
                self._thread is not None
                and self._thread.is_alive()
                and self._kb_hook != 0
                and self._mouse_hook != 0
            )

    @property
    def clutch_active(self) -> bool:
        """Whether the momentary UI clutch (~ key) is currently held."""
        with self._lock:
            return self._clutch_active

    @property
    def last_hook_event_time(self) -> float:
        """Monotonic timestamp of the most recent low-level hook callback."""
        with self._lock:
            return self._last_hook_event_time

    def check_hook_health(self) -> bool:
        """Verify hook subsystem health and cleanly deactivate if hooks died while active."""
        healthy = self.is_healthy
        if not healthy and self.active:
            logger.warning("Hook subsystem unhealthy while capture active; deactivating cleanly.")
            self.deactivate()
        return healthy

    # ── Consumer API (thread-safe) ───────────────────────────────────────

    def consume_mouse_delta(self) -> tuple[int, int]:
        """Return accumulated ``(dx, dy)`` since last call, then reset."""
        with self._lock:
            dx, dy = self._dx, self._dy
            self._dx = self._dy = 0
            return dx, dy

    def consume_wheel_delta(self) -> int:
        """Return accumulated wheel delta since last call, then reset."""
        with self._lock:
            d = self._wheel_delta
            self._wheel_delta = 0
            return d

    def consume_profile_cycle(self) -> bool:
        """Atomically check and consume any pending F9 profile cycle request."""
        with self._lock:
            req = self._profile_cycle_requested
            self._profile_cycle_requested = False
            return req

    def consume_wake_pulse(self) -> bool:
        """Atomically check and consume any pending F7 controller wake request."""
        with self._lock:
            req = self._wake_requested
            self._wake_requested = False
            return req

    def consume_stick_swap(self) -> bool:
        """Atomically check and consume any pending F10 stick swap request."""
        with self._lock:
            req = self._stick_swap_requested
            self._stick_swap_requested = False
            return req

    def consume_blocked_process(self) -> str | None:
        """Atomically check and consume the last process name blocked by the allowlist."""
        with self._lock:
            proc = self._blocked_process
            self._blocked_process = None
            return proc

    def consume_sensitivity_step(self) -> int:
        """Atomically check and consume pending live sensitivity steps (Ctrl+Up/Down)."""
        with self._lock:
            steps = self._sensitivity_steps
            self._sensitivity_steps = 0
            return steps

    def is_osk_mode(self) -> bool:
        """Whether on-screen keyboard (OSK) typing mode is active."""
        with self._lock:
            return self._osk_mode

    @property
    def osk_epoch(self) -> int:
        """Monotonic counter incremented each time OSK typing mode is entered."""
        with self._lock:
            return self._osk_epoch

    def _clear_held_inputs_locked(self, *, clear_keys: bool = True) -> None:
        """Clear accumulated mouse/wheel deltas, mouse buttons, and optionally held keys under lock."""
        if clear_keys:
            self._keys_down.clear()
        self._dx = 0
        self._dy = 0
        self._last_abs_pt = None
        self._wheel_delta = 0
        self._lbutton = False
        self._rbutton = False
        self._mbutton = False
        self._xbutton1 = False
        self._xbutton2 = False

    def set_osk_mode(self, active: bool) -> None:
        """Explicitly set or clear OSK mode."""
        with self._lock:
            was_osk = self._osk_mode
            self._osk_mode = active
            if active and not was_osk:
                self._osk_epoch += 1
                self._clear_held_inputs_locked(clear_keys=True)
            elif not active:
                self._osk_queue.clear()

    def consume_osk_keys(self) -> list[str]:
        """Atomically consume and return all queued OSK characters."""
        with self._lock:
            if not self._osk_queue:
                return []
            keys = list(self._osk_queue)
            self._osk_queue.clear()
            return keys

    @staticmethod
    def get_foreground_window_title() -> str:
        """Query foreground window title."""
        return get_foreground_window_title()

    def reset_held_inputs(self) -> None:
        """Thread-safe reset of accumulated mouse/wheel deltas and mouse button states."""
        with self._lock:
            self._clear_held_inputs_locked(clear_keys=False)
            self._f6_held = False

    def get_keys_pressed(self) -> frozenset[int]:
        """Snapshot of currently held virtual-key codes."""
        with self._lock:
            return frozenset(self._keys_down)

    def get_mouse_buttons(self) -> tuple[bool, bool, bool, bool, bool]:
        """Return ``(left, right, middle, xbutton1, xbutton2)`` button states."""
        with self._lock:
            return (
                self._lbutton,
                self._rbutton,
                self._mbutton,
                self._xbutton1,
                self._xbutton2,
            )

    def get_extra_mouse_buttons(self) -> tuple[bool, bool]:
        """Return ``(xbutton1, xbutton2)`` button states."""
        with self._lock:
            return self._xbutton1, self._xbutton2

    # ── Lifecycle ────────────────────────────────────────────────────────

    def start(self) -> None:
        """Install hooks and start the Win32 message-pump thread."""
        with self._cleanup_lock:
            if self._running:
                return
            self._running = True

        _enable_per_monitor_dpi_awareness()

        # Start asynchronous worker thread for offloaded Win32 calls (UI-03)
        self._last_hook_event_time = time.monotonic()
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="InputHooks-worker",
            daemon=True,
        )
        self._worker_thread.start()

        self._ready.clear()
        self._init_error = None
        self._thread = threading.Thread(
            target=self._pump_thread,
            name="InputHooks-pump",
            daemon=True,
        )
        self._thread.start()

        if not self._ready.wait(timeout=5.0):
            self.stop()
            raise RuntimeError("Hook thread did not start within 5 s")

        if self._init_error is not None:
            self.stop()
            raise self._init_error

        # Register failsafe teardown paths
        atexit.register(self.stop)
        self._install_failsafes()

    def _worker_loop(self) -> None:
        """Background worker thread executing offloaded Win32 calls (UI-03)."""
        while self._running:
            try:
                task = self._work_queue.get(timeout=0.2)
                if task is None:
                    break
                try:
                    task()
                except Exception:
                    pass
                finally:
                    self._work_queue.task_done()
            except queue.Empty:
                continue
            except Exception:
                break

    def _dispatch_win32_call(self, fn: Callable[[], None]) -> None:
        """Offload Win32 call to background worker thread if alive, else execute synchronously (UI-03)."""
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._work_queue.put(fn)
        else:
            with contextlib.suppress(Exception):
                fn()

    def _clear_capture_state_locked(self) -> None:
        """Reset capture state buffers under self._lock without Win32 calls."""
        self._active = False
        self._target_hwnd = 0
        self._target_pid = 0
        self._center_pt = None
        self._last_pt = None
        self._clear_held_inputs_locked(clear_keys=True)
        self._clutch_held = False
        self._clutch_active = False
        self._monitor_rc = None
        self._osk_mode = False
        self._osk_queue.clear()
        self._f6_held = False
        self._last_raw_input_time = 0.0
        self._null_hwnd_streak = 0

    def _deactivate_locked(self) -> None:
        """Reset capture state and release cursor clipping under self._lock."""
        self._clear_capture_state_locked()
        self._toggle_requested = False
        self._recenter_requested = False
        self._unclip_requested = False
        self._pending_deactivate_notify = False
        with contextlib.suppress(Exception):
            _user32.ClipCursor(None)

    def deactivate(self) -> None:
        """Deactivate capture thread-safely and notify callback."""
        with self._lock:
            if not self._active:
                return
            self._deactivate_locked()
        if self._on_toggle is not None:
            with contextlib.suppress(Exception):
                self._on_toggle(False)

    def activate(self) -> None:
        """Activate capture thread-safely, initialize cursor/monitors, and notify callback (UI-01)."""
        with self._lock:
            cur_hwnd = int(_user32.GetForegroundWindow() or 0)
            target_pid = wt.DWORD(0)
            if cur_hwnd != 0:
                with contextlib.suppress(Exception):
                    _user32.GetWindowThreadProcessId(
                        wt.HWND(cur_hwnd), ctypes.byref(target_pid)
                    )

            # Anti-cheat protection: refuse capture outside allowed target processes (SEC-03)
            if (
                not self._allow_any_window
                and self._target_process_allowlist is not None
                and cur_hwnd != 0
            ):
                proc_name = (
                    get_process_image_name(target_pid.value).lower()
                    if target_pid.value != 0
                    else ""
                )
                if not proc_name or proc_name not in self._target_process_allowlist:
                    self._blocked_process = proc_name or "<unknown>"
                    return

            try:
                self._active = True
                self._target_hwnd = cur_hwnd
                self._target_pid = target_pid.value
                self._dx = self._dy = 0
                self._last_abs_pt = None
                self._last_raw_input_time = 0.0
                self._null_hwnd_streak = 0
                self._last_hook_event_time = time.monotonic()
                self._fg_is_allowed = True
                self._recenter_requested = False
                self._unclip_requested = False
                self._pending_deactivate_notify = False
                self._lbutton = False
                self._rbutton = False
                self._mbutton = False
                self._xbutton1 = False
                self._xbutton2 = False
                self._wheel_delta = 0
                self._keys_down.clear()
                if target_pid.value != 0:
                    fg_name = ""
                    with contextlib.suppress(Exception):
                        fg_name = get_process_image_name(target_pid.value).lower()
                    self._fg_is_browser = fg_name in BROWSER_PROCESS_NAMES
                else:
                    self._fg_is_browser = False

                # Determine screen and virtual monitor bounds
                vx = _user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
                vy = _user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
                vw = _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
                vh = _user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
                if vw <= 0 or vh <= 0:
                    sm_cx = _user32.GetSystemMetrics(SM_CXSCREEN)
                    sm_cy = _user32.GetSystemMetrics(SM_CYSCREEN)
                    vx, vy = 0, 0
                    vw = sm_cx if sm_cx > 0 else 1920
                    vh = sm_cy if sm_cy > 0 else 1080

                # Query cursor coordinate on monitor before moving
                cur_pt = wt.POINT()
                cur_xy = None
                if (
                    _user32.GetCursorPos(ctypes.byref(cur_pt))
                    and vx <= cur_pt.x < vx + vw
                    and vy <= cur_pt.y < vy + vh
                ):
                    cur_xy = (cur_pt.x, cur_pt.y)

                cx, cy, rc_mon = _get_screen_center(cur_xy)
                if rc_mon is None:
                    rc_mon = wt.RECT(vx, vy, vx + vw, vy + vh)
                self._monitor_rc = rc_mon

                # Center and clip synchronously (activate already executes off the hook thread)
                _user32.SetCursorPos(cx, cy)
                if rc_mon is not None:
                    with contextlib.suppress(Exception):
                        _user32.ClipCursor(ctypes.byref(rc_mon))

                # Read and validate landed cursor coordinate within bounds
                landed = wt.POINT()
                actual_pt = (cx, cy)
                if (
                    _user32.GetCursorPos(ctypes.byref(landed))
                    and vx <= landed.x < vx + vw
                    and vy <= landed.y < vy + vh
                ):
                    actual_pt = (landed.x, landed.y)

                self._center_pt = actual_pt
                self._last_pt = actual_pt
            except Exception:
                self._deactivate_locked()
                if self._on_toggle is not None:
                    with contextlib.suppress(Exception):
                        self._on_toggle(False)
                return

        if self._on_toggle is not None:
            with contextlib.suppress(Exception):
                self._on_toggle(True)

    def process_pending_actions(self) -> None:
        """Execute queued hook actions (toggles, unclips, clutch recenter, notifications) off-hook."""
        with self._lock:
            do_unclip = self._unclip_requested
            self._unclip_requested = False

            do_deactivate_notify = self._pending_deactivate_notify
            self._pending_deactivate_notify = False

            do_toggle = self._toggle_requested
            self._toggle_requested = False

            do_recenter = self._recenter_requested
            self._recenter_requested = False
            cx_cy = (
                self._center_pt
                if (do_recenter and self._active and not self._clutch_active)
                else None
            )
            mon_rc = self._monitor_rc if cx_cy is not None else None

        if do_unclip:
            with contextlib.suppress(Exception):
                _user32.ClipCursor(None)

        if do_deactivate_notify and self._on_toggle is not None:
            with contextlib.suppress(Exception):
                self._on_toggle(False)

        if do_toggle:
            if self.active:
                self.deactivate()
            else:
                self.activate()

        if do_recenter and cx_cy is not None and self.active and not self.clutch_active:
            if self._is_target_foreground():
                cx, cy = cx_cy
                with contextlib.suppress(Exception):
                    _user32.SetCursorPos(cx, cy)
                if mon_rc is not None:
                    with contextlib.suppress(Exception):
                        _user32.ClipCursor(ctypes.byref(mon_rc))
            else:
                self.deactivate()

    def refresh_foreground_cache(
        self,
        *,
        is_browser: bool | None = None,
        is_allowed: bool | None = None,
    ) -> None:
        """Refresh cached foreground-window flags off the hook thread for O(1) hook checks."""
        if is_browser is None:
            is_browser = self._is_browser_foreground()
        if is_allowed is None:
            with self._lock:
                active = self._active
            if active:
                is_allowed = self._is_target_foreground()
                if (
                    is_allowed
                    and not self._allow_any_window
                    and self._target_process_allowlist is not None
                ):
                    try:
                        cur_hwnd = int(_user32.GetForegroundWindow() or 0)
                        if cur_hwnd == 0:
                            is_allowed = False
                        else:
                            cur_pid = wt.DWORD(0)
                            _user32.GetWindowThreadProcessId(
                                wt.HWND(cur_hwnd), ctypes.byref(cur_pid)
                            )
                            cur_name = (
                                get_process_image_name(cur_pid.value).lower()
                                if cur_pid.value != 0
                                else ""
                            )
                            if not cur_name or cur_name not in self._target_process_allowlist:
                                is_allowed = False
                    except Exception:
                        is_allowed = False
            else:
                is_allowed = True

        with self._lock:
            self._fg_is_browser = bool(is_browser)
            self._fg_is_allowed = bool(is_allowed)

    def _is_browser_foreground(self) -> bool:
        """Check if foreground window belongs to a supported browser (UI-02)."""
        try:
            cur_hwnd = int(_user32.GetForegroundWindow() or 0)
            if cur_hwnd == 0:
                return False
            cur_pid = wt.DWORD(0)
            _user32.GetWindowThreadProcessId(wt.HWND(cur_hwnd), ctypes.byref(cur_pid))
            if cur_pid.value == 0:
                return False
            name = get_process_image_name(cur_pid.value)
            return name in BROWSER_PROCESS_NAMES
        except Exception:
            return False

    def _is_target_foreground(self) -> bool:
        """Check if target HWND or target PID holds foreground focus (UI-08)."""
        with self._lock:
            target_hwnd = self._target_hwnd
            target_pid = self._target_pid

        if target_hwnd == 0 and target_pid == 0:
            return True

        try:
            cur_hwnd = int(_user32.GetForegroundWindow() or 0)
            if cur_hwnd == 0:
                return False
            if target_hwnd != 0 and cur_hwnd == target_hwnd:
                return True
            cur_pid = wt.DWORD(0)
            _user32.GetWindowThreadProcessId(wt.HWND(cur_hwnd), ctypes.byref(cur_pid))
            if target_pid != 0 and cur_pid.value != 0 and cur_pid.value == target_pid:
                return True
            if target_pid != 0 and cur_pid.value != 0:
                target_name = get_process_image_name(target_pid)
                cur_name = get_process_image_name(cur_pid.value)
                if target_name and cur_name and target_name == cur_name:
                    return True
            return False
        except Exception:
            return False

    def check_foreground_window(self) -> bool:
        """Check if target window still has focus; auto-deactivate if lost."""
        with self._lock:
            if not self._active:
                return True
            target = self._target_hwnd
            target_pid = self._target_pid

        try:
            cur_hwnd = int(_user32.GetForegroundWindow() or 0)
        except Exception:
            with self._lock:
                self._fg_is_allowed = False
            self.deactivate()
            return False

        if cur_hwnd == 0:
            if target != 0:
                with self._lock:
                    self._null_hwnd_streak += 1
                    streak = self._null_hwnd_streak
                if streak < 3:
                    return True
                with self._lock:
                    self._null_hwnd_streak = 0
                    self._fg_is_allowed = False
                    self._fg_is_browser = False
                self.deactivate()
                return False
            with self._lock:
                self._null_hwnd_streak = 0
            return True

        with self._lock:
            self._null_hwnd_streak = 0

        # Anti-cheat protection: auto-deactivate if foreground window process is not allowed (SEC-03)
        cur_pid = wt.DWORD(0)
        with contextlib.suppress(Exception):
            _user32.GetWindowThreadProcessId(wt.HWND(cur_hwnd), ctypes.byref(cur_pid))

        if not self._allow_any_window and self._target_process_allowlist is not None:
            cur_name = (
                get_process_image_name(cur_pid.value).lower()
                if cur_pid.value != 0
                else ""
            )
            if not cur_name or cur_name not in self._target_process_allowlist:
                with self._lock:
                    self._fg_is_allowed = False
                self.deactivate()
                return False

        if target == 0:
            # Capture activated without a valid foreground window; bind to current
            cur_pid_dw = wt.DWORD(0)
            with contextlib.suppress(Exception):
                _user32.GetWindowThreadProcessId(wt.HWND(cur_hwnd), ctypes.byref(cur_pid_dw))
            with self._lock:
                if not self._active:
                    return False
                self._target_hwnd = cur_hwnd
                self._target_pid = cur_pid_dw.value
                self._fg_is_allowed = True
            return True

        if cur_hwnd == target:
            with self._lock:
                self._fg_is_allowed = True
            return True

        # cur_hwnd != target: cur_pid already queried above

        if target_pid == 0:
            t_pid = wt.DWORD(0)
            with contextlib.suppress(Exception):
                _user32.GetWindowThreadProcessId(wt.HWND(target), ctypes.byref(t_pid))
            target_pid = t_pid.value
            if target_pid != 0:
                with self._lock:
                    if not self._active:
                        return False
                    self._target_pid = target_pid

        # If previous target was a terminal/console launcher, adopt the newly focused window
        terminal_pids = {os.getpid()}
        if hasattr(os, "getppid"):
            with contextlib.suppress(Exception):
                terminal_pids.add(os.getppid())

        target_name = get_process_image_name(target_pid)
        is_target_terminal = target_pid in terminal_pids or target_name in TERMINAL_PROCESS_NAMES

        if is_target_terminal and cur_pid.value != 0:
            with self._lock:
                if not self._active:
                    return False
                self._target_hwnd = cur_hwnd
                self._target_pid = cur_pid.value
                self._fg_is_allowed = True
            return True

        if cur_pid.value != 0 and cur_pid.value == target_pid:
            with self._lock:
                if not self._active:
                    return False
                self._target_hwnd = cur_hwnd
                self._fg_is_allowed = True
            return True

        # If switching between windows/tabs of the same application (e.g. Chrome tabs, dialogs)
        cur_name = get_process_image_name(cur_pid.value)
        if cur_name and target_name and cur_name == target_name:
            with self._lock:
                if not self._active:
                    return False
                self._target_hwnd = cur_hwnd
                self._target_pid = cur_pid.value
                self._fg_is_allowed = True
                self._fg_is_browser = cur_name.lower() in BROWSER_PROCESS_NAMES
            return True

        with self._lock:
            self._fg_is_allowed = False
        self.deactivate()
        return False

    def stop(self) -> None:
        """Deactivate, unhook, stop the pump, and join the thread."""
        with self._cleanup_lock:
            if not self._running:
                self._force_unhook()
                return
            self._running = False

        # Reset active flag and clear buffers atomically under state lock
        with self._lock:
            self._deactivate_locked()

        # Stop asynchronous worker thread (UI-03)
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._work_queue.put(None)
            self._worker_thread.join(timeout=0.6)
            self._worker_thread = None

        # Immediately detach hooks so OS ceases delivering events
        self._force_unhook()

        # Tell the pump thread to exit with retry loop if needed
        tid = self._thread_id
        cur_thread = threading.current_thread()
        if (
            tid
            and self._thread is not None
            and self._thread is not cur_thread
            and self._thread.is_alive()
        ):
            for _ in range(5):
                if not self._thread.is_alive():
                    break
                with contextlib.suppress(Exception):
                    _user32.PostThreadMessageW(wt.DWORD(tid), WM_QUIT, 0, 0)
                self._thread.join(timeout=0.6)

        with contextlib.suppress(Exception):
            atexit.unregister(self.stop)

        self._restore_failsafes()

    # ── Context Manager ──────────────────────────────────────────────────

    def __enter__(self) -> InputHooks:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.stop()

    # ── Pump Thread & Raw Input ──────────────────────────────────────────

    def _register_and_create_raw_window(self, hmod: wt.HMODULE) -> None:
        """Create message-only window and register for Raw Input mouse sink (UI-04)."""
        try:
            class_name = f"InputHooksRawSink_{id(self)}_{_kernel32.GetCurrentThreadId()}"
            wndclass = WNDCLASSEXW()
            wndclass.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wndclass.lpfnWndProc = self._raw_wnd_proc_ref
            wndclass.hInstance = hmod
            wndclass.lpszClassName = class_name
            atom = _user32.RegisterClassExW(ctypes.byref(wndclass))
            if not atom:
                logger.warning(
                    "RegisterClassExW failed for Raw Input sink window (err=%s)",
                    _kernel32.GetLastError(),
                )
                self._raw_input_registered = False
                return

            self._raw_class_atom = atom
            self._raw_class_name = class_name
            HWND_MESSAGE = wt.HWND(-3)
            hwnd = _user32.CreateWindowExW(
                0,
                class_name,
                "RawInputSinkWindow",
                0,
                0,
                0,
                0,
                0,
                HWND_MESSAGE,
                None,
                hmod,
                None,
            )
            self._raw_hwnd = int(hwnd or 0)
            if not self._raw_hwnd:
                logger.warning(
                    "CreateWindowExW failed for Raw Input sink window (err=%s)",
                    _kernel32.GetLastError(),
                )
                self._raw_input_registered = False
                return

            rid = RAWINPUTDEVICE()
            rid.usUsagePage = HID_USAGE_PAGE_GENERIC
            rid.usUsage = HID_USAGE_GENERIC_MOUSE
            rid.dwFlags = RIDEV_INPUTSINK
            rid.hwndTarget = wt.HWND(self._raw_hwnd)
            self._raw_input_registered = bool(
                _user32.RegisterRawInputDevices(
                    ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE)
                )
            )
            if not self._raw_input_registered:
                logger.warning(
                    "RegisterRawInputDevices failed for mouse sink (err=%s)",
                    _kernel32.GetLastError(),
                )
        except Exception as exc:
            logger.warning("Raw Input sink initialization failed: %s", exc)
            self._raw_input_registered = False

    def _cleanup_raw_input_window(self) -> None:
        """Unregister Raw Input and destroy the sink window on the pump thread (UI-04)."""
        try:
            if self._raw_hwnd:
                rid = RAWINPUTDEVICE()
                rid.usUsagePage = HID_USAGE_PAGE_GENERIC
                rid.usUsage = HID_USAGE_GENERIC_MOUSE
                rid.dwFlags = RIDEV_REMOVE
                rid.hwndTarget = None
                with contextlib.suppress(Exception):
                    _user32.RegisterRawInputDevices(
                        ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE)
                    )
                with contextlib.suppress(Exception):
                    _user32.DestroyWindow(wt.HWND(self._raw_hwnd))
                self._raw_hwnd = 0
            self._raw_input_registered = False

            if self._raw_class_atom and self._raw_class_name:
                with contextlib.suppress(Exception):
                    hmod = _kernel32.GetModuleHandleW(None)
                    _user32.UnregisterClassW(self._raw_class_name, hmod)
                self._raw_class_atom = 0
                self._raw_class_name = ""
        except Exception:
            pass

    def _raw_input_wnd_proc(
        self,
        hwnd: int,
        uMsg: int,
        wParam: int,
        lParam: int,
    ) -> int:
        """Window procedure for Raw Input message sink window (UI-04)."""
        if uMsg == WM_INPUT:
            self._handle_raw_input(lParam)
        return int(
            _user32.DefWindowProcW(
                wt.HWND(hwnd),
                wt.UINT(uMsg),
                wt.WPARAM(wParam),
                wt.LPARAM(lParam),
            )
        )

    def _record_raw_mouse_delta(self, dx: int, dy: int) -> None:
        """Thread-safely record relative hardware mouse delta (UI-04)."""
        if dx != 0 or dy != 0:
            with self._lock:
                if self._active and not self._clutch_active:
                    self._dx += dx
                    self._dy += dy
                    self._last_raw_input_time = time.monotonic()

    def _record_absolute_mouse_pos(self, px: int, py: int) -> None:
        """Convert absolute pointer coordinates into relative deltas without initial jumps."""
        with self._lock:
            if not self._active or self._clutch_active:
                self._last_abs_pt = None
                return
            if self._last_abs_pt is None:
                self._last_abs_pt = (px, py)
                return
            dx = px - self._last_abs_pt[0]
            dy = py - self._last_abs_pt[1]
            self._last_abs_pt = (px, py)
            if dx != 0 or dy != 0:
                self._dx += dx
                self._dy += dy
                self._last_raw_input_time = time.monotonic()

    def _handle_raw_input(self, lParam: int) -> None:
        """Extract relative or absolute hardware mouse deltas from WM_INPUT (UI-04)."""
        try:
            raw = RAWINPUT()
            size = wt.UINT(ctypes.sizeof(RAWINPUT))
            ret = _user32.GetRawInputData(
                ctypes.c_void_p(lParam),
                RID_INPUT,
                ctypes.byref(raw),
                ctypes.byref(size),
                ctypes.sizeof(RAWINPUTHEADER),
            )
            if ret != 0xFFFFFFFF and raw.header.dwType == RIM_TYPEMOUSE:
                flags = raw.data.mouse.usFlags
                if flags & MOUSE_MOVE_ABSOLUTE:
                    is_virtual = bool(flags & MOUSE_VIRTUAL_DESKTOP)
                    width = (
                        _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN if is_virtual else SM_CXSCREEN)
                        or 1920
                    )
                    height = (
                        _user32.GetSystemMetrics(SM_CYVIRTUALSCREEN if is_virtual else SM_CYSCREEN)
                        or 1080
                    )
                    px = round(int(raw.data.mouse.lLastX) * width / 65535.0)
                    py = round(int(raw.data.mouse.lLastY) * height / 65535.0)
                    self._record_absolute_mouse_pos(px, py)
                else:
                    self._record_raw_mouse_delta(
                        int(raw.data.mouse.lLastX),
                        int(raw.data.mouse.lLastY),
                    )
        except Exception:
            pass

    def _pump_thread(self) -> None:
        """Install hooks, run the Win32 message loop, unhook on exit."""
        try:
            msg = wt.MSG()
            # Force message queue allocation on this thread
            _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            self._thread_id = _kernel32.GetCurrentThreadId()

            hmod = _kernel32.GetModuleHandleW(None)

            # Keyboard hook
            self._kb_hook = _user32.SetWindowsHookExW(
                WH_KEYBOARD_LL,
                self._kb_proc_ref,
                hmod,
                0,
            )
            if not self._kb_hook:
                raise OSError(f"SetWindowsHookExW(WH_KEYBOARD_LL) failed: {ctypes.WinError()}")

            # Mouse hook
            self._mouse_hook = _user32.SetWindowsHookExW(
                WH_MOUSE_LL,
                self._mouse_proc_ref,
                hmod,
                0,
            )
            if not self._mouse_hook:
                _user32.UnhookWindowsHookEx(self._kb_hook)
                self._kb_hook = 0
                raise OSError(f"SetWindowsHookExW(WH_MOUSE_LL) failed: {ctypes.WinError()}")

            # Create hidden message-only window and register Raw Input (UI-04)
            self._register_and_create_raw_window(hmod)

            self._ready.set()

            # Message pump loop
            while True:
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self._init_error = exc
            self._ready.set()
        finally:
            self._cleanup_raw_input_window()
            self._force_unhook()

    def _force_unhook(self) -> None:
        """Unhook both hooks if still installed (idempotent, thread-safe, reentrant)."""
        with self._cleanup_lock:
            kb = self._kb_hook
            ms = self._mouse_hook
            if kb:
                try:
                    if (
                        _user32.UnhookWindowsHookEx(kb) or _kernel32.GetLastError() == 1404
                    ):  # ERROR_INVALID_HOOK_HANDLE
                        self._kb_hook = 0
                except Exception:
                    self._kb_hook = 0
            if ms:
                try:
                    if _user32.UnhookWindowsHookEx(ms) or _kernel32.GetLastError() == 1404:
                        self._mouse_hook = 0
                except Exception:
                    self._mouse_hook = 0
        with contextlib.suppress(Exception):
            _user32.ClipCursor(None)

    # ── Hook Callbacks ───────────────────────────────────────────────────

    def _keyboard_ll_proc(
        self,
        nCode: int,
        wParam: int,
        lParam: int,
    ) -> int:
        """``WH_KEYBOARD_LL`` callback — capture keys, handle F8/F9 or pass through."""
        try:
            if nCode < 0:
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            with self._lock:
                self._last_hook_event_time = time.monotonic()

            kbd = ctypes.cast(
                lParam,
                ctypes.POINTER(KBDLLHOOKSTRUCT),
            ).contents
            raw_vk: int = kbd.vkCode
            # Virtual key code sanitization: must be within valid 1..255 byte boundary
            if raw_vk <= 0 or raw_vk > 0xFF:
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            vk: int = raw_vk & 0xFF
            is_injected = bool(kbd.flags & LLKHF_INJECTED_MASK)

            # ── Toggle key (F8) ──
            if vk == self._toggle_vk:
                if not is_injected:
                    with self._lock:
                        if wParam in _KEY_DOWN_MSGS and not self._f8_held:
                            self._f8_held = True
                            self._toggle_requested = not self._toggle_requested
                            if (
                                self._worker_thread is not None
                                and self._worker_thread.is_alive()
                            ):
                                self._work_queue.put(self.process_pending_actions)
                        elif wParam in _KEY_UP_MSGS:
                            self._f8_held = False

                # NEVER swallow the toggle key
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── Profile cycle hotkey (F9) ──
            if vk == VK_F9:
                with self._lock:
                    if not is_injected:
                        if wParam in _KEY_DOWN_MSGS and not self._f9_held:
                            self._f9_held = True
                            self._profile_cycle_requested = True
                        elif wParam in _KEY_UP_MSGS:
                            self._f9_held = False
                    is_active = self._active

                # When active, swallow F9 so game UI never sees it
                if is_active:
                    return 1
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── Controller wakeup hotkey (F7) ──
            if vk == VK_F7:
                with self._lock:
                    if not is_injected:
                        if wParam in _KEY_DOWN_MSGS and not self._f7_held:
                            self._f7_held = True
                            self._wake_requested = True
                        elif wParam in _KEY_UP_MSGS:
                            self._f7_held = False
                    # UI-02: Swallow F7 when active or cached foreground is a browser
                    should_swallow = self._active or self._fg_is_browser

                if should_swallow:
                    return 1

                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── Stick swap hotkey (F10) ──
            if vk == VK_F10:
                with self._lock:
                    if not is_injected:
                        if wParam in _KEY_DOWN_MSGS and not self._f10_held:
                            self._f10_held = True
                            self._stick_swap_requested = True
                        elif wParam in _KEY_UP_MSGS:
                            self._f10_held = False
                    is_active = self._active

                # When active, swallow F10 so game UI never sees it
                if is_active:
                    return 1
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── Live sensitivity step hotkeys (Ctrl+Up / Ctrl+Down) (GAM-02) ──
            with self._lock:
                if vk in (VK_CONTROL, VK_LCONTROL, VK_RCONTROL) and wParam in _KEY_UP_MSGS:
                    self._ctrl_up_held = False
                    self._ctrl_down_held = False

                ctrl_pressed = bool(
                    self._keys_down.intersection({VK_CONTROL, VK_LCONTROL, VK_RCONTROL})
                )
                is_active = self._active

                if ctrl_pressed and vk in (VK_UP, VK_DOWN) and not is_injected:
                    if wParam in _KEY_DOWN_MSGS:
                        if vk == VK_UP and not self._ctrl_up_held:
                            self._ctrl_up_held = True
                            self._sensitivity_steps += 1
                        elif vk == VK_DOWN and not self._ctrl_down_held:
                            self._ctrl_down_held = True
                            self._sensitivity_steps -= 1
                    elif wParam in _KEY_UP_MSGS:
                        if vk == VK_UP:
                            self._ctrl_up_held = False
                        elif vk == VK_DOWN:
                            self._ctrl_down_held = False

            if ctrl_pressed and vk in (VK_UP, VK_DOWN):
                if is_active:
                    return 1
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── Momentary UI Clutch Hotkey (~ / Backtick) ──
            if vk == VK_OEM_3:
                with self._lock:
                    is_active = self._active
                    if not is_injected and is_active:
                        if wParam in _KEY_DOWN_MSGS and not self._clutch_held:
                            self._clutch_held = True
                            self._clutch_active = True
                            self._clear_held_inputs_locked(clear_keys=True)
                            self._unclip_requested = True
                            if (
                                self._worker_thread is not None
                                and self._worker_thread.is_alive()
                            ):
                                self._work_queue.put(self.process_pending_actions)
                        elif wParam in _KEY_UP_MSGS:
                            self._clutch_held = False
                            if self._fg_is_allowed:
                                self._clutch_active = False
                                if self._center_pt is not None:
                                    self._last_pt = self._center_pt
                                self._recenter_requested = True
                            else:
                                self._clear_capture_state_locked()
                                self._unclip_requested = True
                                self._pending_deactivate_notify = True
                                is_active = False
                            if (
                                self._worker_thread is not None
                                and self._worker_thread.is_alive()
                            ):
                                self._work_queue.put(self.process_pending_actions)

                # When active, swallow VK_OEM_3 so backtick is never typed into browser forms/games
                if is_active:
                    return 1
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── Auto-Deactivate on Window Switch (Alt+Tab / Win key) ──
            should_deactivate_switch = False
            if vk in (VK_LWIN, VK_RWIN) or (bool(kbd.flags & LLKHF_ALTDOWN) and vk == VK_TAB):
                with self._lock:
                    if self._active:
                        self._clear_capture_state_locked()
                        self._unclip_requested = True
                        self._pending_deactivate_notify = True
                        if (
                            self._worker_thread is not None
                            and self._worker_thread.is_alive()
                        ):
                            self._work_queue.put(self.process_pending_actions)
                        should_deactivate_switch = True

            if should_deactivate_switch:
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── Clutch active: pass all keys through to Windows/Chrome ──
            with self._lock:
                clutch_active = self._clutch_active
            if clutch_active:
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── OSK toggle hotkey (F6) ──
            if vk == VK_F6:
                with self._lock:
                    is_active = self._active
                    if not is_injected:
                        if wParam in _KEY_DOWN_MSGS and not self._f6_held:
                            self._f6_held = True
                            if is_active:
                                self._osk_mode = not self._osk_mode
                                if self._osk_mode:
                                    self._osk_epoch += 1
                                    self._clear_held_inputs_locked(clear_keys=True)
                                else:
                                    self._osk_queue.clear()
                        elif wParam in _KEY_UP_MSGS:
                            self._f6_held = False

                if is_active:
                    return 1
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── OSK mode active: handle Escape, typing keys, and swallow all others ──
            with self._lock:
                osk_active = self._active and self._osk_mode
            if osk_active:
                if vk == VK_ESCAPE:
                    if wParam in _KEY_DOWN_MSGS:
                        with self._lock:
                            self._osk_mode = False
                            self._osk_queue.clear()
                    return 1

                if vk in OSK_KEY_MAP:
                    if not is_injected and wParam in _KEY_DOWN_MSGS:
                        with self._lock:
                            if self._osk_mode:
                                self._osk_queue.append(OSK_KEY_MAP[vk])
                    return 1

                return 1

            # ── Additional configured passthrough keys ──
            if vk in self._passthrough_keys:
                return int(
                    _user32.CallNextHookEx(
                        self._kb_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            # ── Active → record and swallow ──
            should_swallow = False
            with self._lock:
                if self._active:
                    should_swallow = True
                    if not is_injected:
                        if wParam in _KEY_DOWN_MSGS:
                            self._keys_down.add(vk)
                        elif wParam in _KEY_UP_MSGS:
                            was_held = vk in self._keys_down
                            if was_held:
                                self._keys_down.discard(vk)
                            else:
                                should_swallow = False
            if should_swallow:
                return 1

        except Exception:
            pass

        return int(_user32.CallNextHookEx(self._kb_hook, nCode, wParam, lParam))

    def _mouse_ll_proc(
        self,
        nCode: int,
        wParam: int,
        lParam: int,
    ) -> int:
        """``WH_MOUSE_LL`` callback — capture mouse or pass through."""
        try:
            if nCode < 0:
                return int(
                    _user32.CallNextHookEx(
                        self._mouse_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            with self._lock:
                self._last_hook_event_time = time.monotonic()
                pass_through = not self._active or self._clutch_active
            if pass_through:
                return int(
                    _user32.CallNextHookEx(
                        self._mouse_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

            mouse = ctypes.cast(
                lParam,
                ctypes.POINTER(MSLLHOOKSTRUCT),
            ).contents

            # Ignore injected synthetic events (e.g. from SendInput)
            if mouse.flags & LLMHF_INJECTED_MASK:
                return 1

            msg: int = wParam

            pass_through_locked = False
            with self._lock:
                if not self._active or self._clutch_active:
                    pass_through_locked = True
                else:
                    # ── Movement → swallowed when active; fallback deltas if Raw Input is absent/stale ──
                    if msg == WM_MOUSEMOVE:
                        if (
                            not self._raw_input_registered
                            or (time.monotonic() - self._last_raw_input_time) > 0.15
                        ) and self._center_pt is not None:
                            cx, cy = self._center_pt
                            dx = mouse.pt.x - cx
                            dy = mouse.pt.y - cy
                            if abs(dx) <= 1200 and abs(dy) <= 1200:
                                self._dx += max(-500, min(500, dx))
                                self._dy += max(-500, min(500, dy))
                        return 1

                    # ── Standard buttons down (including double-clicks) ──
                    btn = _BTN_DOWN_MAP.get(msg)
                    if btn is not None:
                        if btn == "left":
                            self._lbutton = True
                        elif btn == "right":
                            self._rbutton = True
                        else:
                            self._mbutton = True
                        return 1

                    # ── Standard buttons up ──
                    btn = _BTN_UP_MAP.get(msg)
                    if btn is not None:
                        if btn == "left":
                            self._lbutton = False
                        elif btn == "right":
                            self._rbutton = False
                        else:
                            self._mbutton = False
                        return 1

                    # ── X buttons down (thumb buttons, including double-clicks) ──
                    if msg in (WM_XBUTTONDOWN, WM_XBUTTONDBLCLK):
                        xbtn = (mouse.mouseData >> 16) & 0xFFFF
                        if xbtn & XBUTTON1:
                            self._xbutton1 = True
                        if xbtn & XBUTTON2:
                            self._xbutton2 = True
                        return 1

                    # ── X buttons up ──
                    if msg == WM_XBUTTONUP:
                        xbtn = (mouse.mouseData >> 16) & 0xFFFF
                        if xbtn & XBUTTON1:
                            self._xbutton1 = False
                        if xbtn & XBUTTON2:
                            self._xbutton2 = False
                        return 1

                    # ── Horizontal wheel ignored to prevent trackpad gesture weapon swaps (UI-08) ──
                    if msg == WM_MOUSEHWHEEL:
                        return 1

                    # ── Mouse wheel (signed 16-bit delta via bitwise extraction) ──
                    if msg == WM_MOUSEWHEEL:
                        raw: int = mouse.mouseData
                        hiword: int = (raw >> 16) & 0xFFFF
                        delta: int = hiword if hiword < 0x8000 else hiword - 0x10000
                        self._wheel_delta += delta
                        return 1

                    return 1

            if pass_through_locked:
                return int(
                    _user32.CallNextHookEx(
                        self._mouse_hook,
                        nCode,
                        wParam,
                        lParam,
                    )
                )

        except Exception:
            pass

        return int(
            _user32.CallNextHookEx(
                self._mouse_hook,
                nCode,
                wParam,
                lParam,
            )
        )

    # ── Console Control Handler ──────────────────────────────────────────

    def _console_ctrl_handler(self, ctrl_type: int) -> int:
        """Handle console close, break, or shutdown events cleanly without masking downstream handlers."""
        self.stop()
        # Return 0 (FALSE) so downstream application handlers (e.g. AppLifecycle) receive the event!
        return 0

    # ── Failsafe Registration ────────────────────────────────────────────

    def _install_failsafes(self) -> None:
        """Register SIGINT/SIGTERM, console ctrl, and excepthook overrides."""
        # Console control handler for Windows CLI / Close Window events
        self._console_ctrl_routine = PHANDLER_ROUTINE(self._console_ctrl_handler)
        if not _kernel32.SetConsoleCtrlHandler(self._console_ctrl_routine, True):
            self._console_ctrl_routine = None

        # Signal handlers (main thread only)
        if threading.current_thread() is threading.main_thread():
            self._orig_sigint = signal.getsignal(signal.SIGINT)
            self._orig_sigterm = signal.getsignal(signal.SIGTERM)

            def _sig_handler(signum: int, frame: object) -> None:
                self.stop()
                if signum == signal.SIGINT:
                    raise KeyboardInterrupt
                sys.exit(128 + signum)

            signal.signal(signal.SIGINT, _sig_handler)
            signal.signal(signal.SIGTERM, _sig_handler)

        # sys.excepthook and threading.excepthook
        self._orig_excepthook = sys.excepthook
        self._orig_threading_excepthook = threading.excepthook

        def _excepthook(
            etype: type[BaseException],
            val: BaseException,
            tb: TracebackType | None,
        ) -> None:
            self.stop()
            self._orig_excepthook(etype, val, tb)

        def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
            self.stop()
            self._orig_threading_excepthook(args)

        sys.excepthook = _excepthook
        threading.excepthook = _thread_excepthook

    def _restore_failsafes(self) -> None:
        """Restore original console handler, signal handlers, and excepthooks."""
        if self._console_ctrl_routine is not None:
            routine = self._console_ctrl_routine
            self._console_ctrl_routine = None
            with contextlib.suppress(Exception):
                _kernel32.SetConsoleCtrlHandler(routine, False)

        if threading.current_thread() is threading.main_thread():
            try:
                signal.signal(signal.SIGINT, self._orig_sigint)
                signal.signal(signal.SIGTERM, self._orig_sigterm)
            except (OSError, ValueError):
                pass
        with contextlib.suppress(Exception):
            sys.excepthook = self._orig_excepthook
        with contextlib.suppress(Exception):
            threading.excepthook = self._orig_threading_excepthook


# ── Class Alias ──────────────────────────────────────────────────────────

InputHookManager = InputHooks


# ── Self-test ────────────────────────────────────────────────────────────


def main() -> None:
    """Run a 10-second self-test: press F8 to toggle, Ctrl+C to quit."""
    print("InputHooks self-test")
    print("=" * 55)
    print("  Press F8 to toggle capture ON / OFF.")
    print("  Press F9 to test profile cycle flag.")
    print("  While ON every key / mouse event is swallowed.")
    print("  Press Ctrl+C to exit early.")
    print("  Auto-exits after 10 seconds.")
    print("=" * 55, "\n")

    def _on_toggle(now_active: bool) -> None:
        tag = "ON  ✓" if now_active else "OFF ✗"
        print(f"  [F8] Capture toggled → {tag}")

    hooks = InputHooks(on_toggle=_on_toggle, allow_any_window=True)

    try:
        with hooks:
            print(
                f"  RawInput sink: {'OK' if hooks._raw_input_registered else 'FAILED'}"
                f" (hwnd={hooks._raw_hwnd})\n"
            )
            t0 = time.monotonic()
            while time.monotonic() - t0 < 10.0:
                time.sleep(0.20)
                hooks.process_pending_actions()
                hooks.refresh_foreground_cache()
                if hooks.consume_profile_cycle():
                    print("  [F9] Profile cycle consumed!")

                if not hooks.active:
                    continue

                dx, dy = hooks.consume_mouse_delta()
                wheel = hooks.consume_wheel_delta()
                keys = hooks.get_keys_pressed()
                lb, rb, mb, x1, x2 = hooks.get_mouse_buttons()

                parts: list[str] = []
                if dx or dy:
                    parts.append(f"mouse Δ({dx:+d}, {dy:+d})")
                if wheel:
                    parts.append(f"wheel {wheel:+d}")
                if keys:
                    vk_hex = [f"0x{k:02X}" for k in sorted(keys)]
                    parts.append(f"keys [{', '.join(vk_hex)}]")
                btns = (
                    ("L" if lb else "")
                    + ("R" if rb else "")
                    + ("M" if mb else "")
                    + ("X1" if x1 else "")
                    + ("X2" if x2 else "")
                )
                if btns:
                    parts.append(f"btn [{btns}]")
                if parts:
                    print(f"    {' │ '.join(parts)}")

    except KeyboardInterrupt:
        print("\n  [Ctrl+C] Interrupted — cleaning up.")

    print("\nSelf-test finished. All hooks released.")


if __name__ == "__main__":
    main()
