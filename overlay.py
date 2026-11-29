"""Lightweight click-through Win32 corner status HUD overlay for xbox-control.

Fixes UI-07 by providing real-time in-stream visual feedback for Capture status,
Clutch status, active profile name, and mouse stick assignment without stealing
keyboard or mouse focus from fullscreen games or browsers (Chrome, Edge, etc.).
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import logging
import os
import sys
import threading
from types import TracebackType
from typing import Any

logger = logging.getLogger("vg_mapper.overlay")

# ── Win32 Window & Style Constants ──────────────────────────────────────

WS_POPUP: int = 0x80000000

WS_EX_TRANSPARENT: int = 0x00000020
WS_EX_LAYERED: int = 0x00080000
WS_EX_TOPMOST: int = 0x00000008
WS_EX_NOACTIVATE: int = 0x08000000
WS_EX_TOOLWINDOW: int = 0x00000080

SW_SHOWNOACTIVATE: int = 4
SW_HIDE: int = 0

HWND_TOPMOST: int = -1
SWP_NOSIZE: int = 0x0001
SWP_NOMOVE: int = 0x0002
SWP_NOACTIVATE: int = 0x0010
SWP_SHOWWINDOW: int = 0x0040

LWA_COLORKEY: int = 0x00000001
LWA_ALPHA: int = 0x00000002

WM_DESTROY: int = 0x0002
WM_PAINT: int = 0x000F
WM_CLOSE: int = 0x0010
WM_QUIT: int = 0x0012
WM_ERASEBKGND: int = 0x0014
WM_MOUSEACTIVATE: int = 0x0021
WM_USER: int = 0x0400

MA_NOACTIVATE: int = 0x0003

CS_HREDRAW: int = 0x0002
CS_VREDRAW: int = 0x0001

SRCCOPY: int = 0x00CC0020
TRANSPARENT: int = 1


# ── Color Helper & Theme Palettes ───────────────────────────────────────


def _rgb(r: int, g: int, b: int) -> int:
    """Pack RGB components into Win32 COLORREF format (0x00bbggrr)."""
    return (r & 0xFF) | ((g & 0xFF) << 8) | ((b & 0xFF) << 16)


# Transparent colorkey for layered window background (pure magenta)
COLORKEY_REF: int = _rgb(255, 0, 255)

# Pill styling colors
PILL_BG_COLOR: int = _rgb(24, 24, 28)  # Dark charcoal
PILL_BORDER_COLOR: int = _rgb(58, 58, 66)  # Subtle border

# Status indicator colors
COLOR_ACTIVE_ON: int = _rgb(34, 197, 94)  # Vibrant emerald green
COLOR_ACTIVE_OFF: int = _rgb(239, 68, 68)  # Muted red
COLOR_PROFILE: int = _rgb(243, 244, 246)  # Crisp white
COLOR_STICK: int = _rgb(56, 189, 248)  # Sky blue
COLOR_CLUTCH_ON: int = _rgb(245, 158, 11)  # Amber / gold
COLOR_CLUTCH_OFF: int = _rgb(85, 90, 100)  # Dimmed gray
COLOR_SEPARATOR: int = _rgb(70, 75, 85)  # Subtle divider
COLOR_OSK: int = _rgb(245, 158, 11)  # Amber / gold for OSK badge
COLOR_CONTEXT: int = _rgb(192, 132, 252)  # Soft purple for context label
COLOR_ALERT: int = _rgb(255, 69, 0)  # Red / Orange alert


# ── Win32 Types and Function Prototypes ──────────────────────────────────

if ctypes.sizeof(ctypes.c_void_p) == 8:
    LRESULT: type[ctypes.c_int64] = ctypes.c_int64
else:
    LRESULT: type[ctypes.c_int32] = ctypes.c_int32  # type: ignore[no-redef]

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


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
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class PAINTSTRUCT(ctypes.Structure):
    """Win32 PAINTSTRUCT structure."""

    _fields_ = [
        ("hdc", wt.HDC),
        ("fErase", wt.BOOL),
        ("rcPaint", wt.RECT),
        ("fRestore", wt.BOOL),
        ("fIncUpdate", wt.BOOL),
        ("rgbReserved", wt.BYTE * 32),
    ]


class SIZE(ctypes.Structure):
    """Win32 SIZE structure."""

    _fields_ = [
        ("cx", ctypes.c_long),
        ("cy", ctypes.c_long),
    ]


_user32: Any = None
_gdi32: Any = None
_kernel32: Any = None

if sys.platform == "win32":
    try:
        _user32 = ctypes.windll.user32
        _gdi32 = ctypes.windll.gdi32
        _kernel32 = ctypes.windll.kernel32

        # User32 prototypes
        _user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        _user32.DefWindowProcW.restype = LRESULT

        _user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        _user32.RegisterClassExW.restype = wt.ATOM

        _user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
        _user32.UnregisterClassW.restype = wt.BOOL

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

        _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        _user32.ShowWindow.restype = wt.BOOL

        _user32.SetWindowPos.argtypes = [
            wt.HWND,
            wt.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wt.UINT,
        ]
        _user32.SetWindowPos.restype = wt.BOOL

        _user32.SetLayeredWindowAttributes.argtypes = [
            wt.HWND,
            wt.COLORREF,
            wt.BYTE,
            wt.DWORD,
        ]
        _user32.SetLayeredWindowAttributes.restype = wt.BOOL

        _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        _user32.GetSystemMetrics.restype = ctypes.c_int

        _user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        _user32.GetClientRect.restype = wt.BOOL

        _user32.InvalidateRect.argtypes = [wt.HWND, ctypes.c_void_p, wt.BOOL]
        _user32.InvalidateRect.restype = wt.BOOL

        _user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
        _user32.BeginPaint.restype = wt.HDC

        _user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
        _user32.EndPaint.restype = wt.BOOL

        _user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
        _user32.FillRect.restype = ctypes.c_int

        _user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        _user32.PostMessageW.restype = wt.BOOL

        _user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
        _user32.PostThreadMessageW.restype = wt.BOOL

        _user32.PostQuitMessage.argtypes = [ctypes.c_int]
        _user32.PostQuitMessage.restype = None

        _user32.GetMessageW.argtypes = [
            ctypes.POINTER(wt.MSG),
            wt.HWND,
            wt.UINT,
            wt.UINT,
        ]
        _user32.GetMessageW.restype = wt.BOOL

        _user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
        _user32.TranslateMessage.restype = wt.BOOL

        _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
        _user32.DispatchMessageW.restype = LRESULT

        # Gdi32 prototypes
        _gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
        _gdi32.CreateCompatibleDC.restype = wt.HDC

        _gdi32.DeleteDC.argtypes = [wt.HDC]
        _gdi32.DeleteDC.restype = wt.BOOL

        _gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
        _gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP

        _gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        _gdi32.SelectObject.restype = wt.HGDIOBJ

        _gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
        _gdi32.DeleteObject.restype = wt.BOOL

        _gdi32.CreateSolidBrush.argtypes = [wt.COLORREF]
        _gdi32.CreateSolidBrush.restype = wt.HBRUSH

        _gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.COLORREF]
        _gdi32.CreatePen.restype = wt.HPEN

        _gdi32.RoundRect.argtypes = [
            wt.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        _gdi32.RoundRect.restype = wt.BOOL

        _gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
        _gdi32.SetBkMode.restype = ctypes.c_int

        _gdi32.SetTextColor.argtypes = [wt.HDC, wt.COLORREF]
        _gdi32.SetTextColor.restype = wt.COLORREF

        _gdi32.CreateFontW.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wt.DWORD,
            wt.DWORD,
            wt.DWORD,
            wt.DWORD,
            wt.DWORD,
            wt.DWORD,
            wt.DWORD,
            wt.DWORD,
            wt.LPCWSTR,
        ]
        _gdi32.CreateFontW.restype = wt.HFONT

        _gdi32.GetTextExtentPoint32W.argtypes = [
            wt.HDC,
            wt.LPCWSTR,
            ctypes.c_int,
            ctypes.POINTER(SIZE),
        ]
        _gdi32.GetTextExtentPoint32W.restype = wt.BOOL

        _gdi32.TextOutW.argtypes = [
            wt.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wt.LPCWSTR,
            ctypes.c_int,
        ]
        _gdi32.TextOutW.restype = wt.BOOL

        _gdi32.BitBlt.argtypes = [
            wt.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wt.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wt.DWORD,
        ]
        _gdi32.BitBlt.restype = wt.BOOL

        # Kernel32 prototypes
        _kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        _kernel32.GetModuleHandleW.restype = wt.HINSTANCE

        _kernel32.GetCurrentThreadId.argtypes = []
        _kernel32.GetCurrentThreadId.restype = wt.DWORD

        _kernel32.GetLastError.argtypes = []
        _kernel32.GetLastError.restype = wt.DWORD

    except Exception:
        logger.exception("Failed to initialize Win32 APIs for StatusOverlay.")
        _user32 = None
        _gdi32 = None
        _kernel32 = None


# ── StatusOverlay Implementation ─────────────────────────────────────────


class StatusOverlay:
    """Thread-safe click-through Win32 corner status HUD overlay.

    Displays Capture status (ON/OFF), Clutch status (~ Clutch), active profile
    name, and mouse stick assignment. Uses WS_EX_TRANSPARENT, WS_EX_LAYERED,
    WS_EX_TOPMOST, and WS_EX_NOACTIVATE so it never steals focus from games
    or browsers and allows mouse clicks to pass through completely.

    If enabled is False, all methods are no-ops.
    """

    def __init__(
        self,
        enabled: bool = True,
        *,
        width: int = 540,
        height: int = 34,
        x: int | None = None,
        y: int | None = None,
    ) -> None:
        """Initialize the StatusOverlay.

        Parameters
        ----------
        enabled:
            Whether the overlay is active. If False, methods are no-ops.
        width:
            Width of the overlay window in pixels (default 540).
        height:
            Height of the overlay window in pixels (default 34).
        x:
            Horizontal screen position. Defaults to top-right corner.
        y:
            Vertical screen position. Defaults to 16 pixels from top.
        """
        self._enabled = bool(enabled)
        self._width = max(100, int(width))
        self._height = max(20, int(height))
        self._x = x
        self._y = y

        self._lock = threading.Lock()
        self._active: bool = False
        self._clutch: bool = False
        self._profile_name: str = "Default"
        self._mouse_stick: str = "RS"
        self._slot_alert: str | None = None
        self._osk_active: bool = False
        self._context_label: str | None = None

        self._hwnd: int | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._wnd_proc_cb: Any = None
        self._ready_event = threading.Event()
        self._stopped: bool = False
        self._stop_requested: bool = False

        if not self._enabled:
            return

        if sys.platform != "win32" or _user32 is None or _gdi32 is None or _kernel32 is None:
            logger.info("StatusOverlay disabled: Win32 API not available.")
            self._enabled = False
            return

        self._thread = threading.Thread(
            target=self._run_ui_loop,
            name="StatusOverlayThread",
            daemon=True,
        )
        self._thread.start()

        # Wait up to 2.0s for the window to be initialized
        if not self._ready_event.wait(timeout=2.0):
            logger.warning("StatusOverlay window creation timed out.")

    @property
    def enabled(self) -> bool:
        """Return True if overlay is enabled."""
        return self._enabled

    @property
    def is_alive(self) -> bool:
        """Return True if the overlay UI thread is running."""
        return bool(self._thread and self._thread.is_alive())

    @property
    def hwnd(self) -> int | None:
        """Return the native window HWND, or None if not created."""
        with self._lock:
            return self._hwnd

    @property
    def active(self) -> bool:
        """Return current Capture active state."""
        with self._lock:
            return self._active

    @property
    def clutch(self) -> bool:
        """Return current Clutch state."""
        with self._lock:
            return self._clutch

    @property
    def profile_name(self) -> str:
        """Return current active profile name."""
        with self._lock:
            return self._profile_name

    @property
    def mouse_stick(self) -> str:
        """Return current mouse stick assignment."""
        with self._lock:
            return self._mouse_stick

    @property
    def osk_active(self) -> bool:
        """Return True if OSK mode is active."""
        with self._lock:
            return self._osk_active

    @property
    def context_label(self) -> str | None:
        """Return current context label (e.g., 'Dashboard', 'Game'), or None."""
        with self._lock:
            return self._context_label

    def update(
        self,
        active: bool,
        clutch: bool,
        profile_name: str,
        mouse_stick: str,
        slot_alert: str | None = None,
        osk_active: bool = False,
        context_label: str | None = None,
    ) -> None:
        """Update HUD status text and repaint the overlay window.

        Thread-safe: can be called from the main thread or tick loop.

        Parameters
        ----------
        active:
            Whether mouse/keyboard capture is active (ON/OFF).
        clutch:
            Whether clutch mode is engaged (~ Clutch).
        profile_name:
            Active profile name (e.g., 'Default', 'Shooter').
        mouse_stick:
            Active mouse stick ('LS' or 'RS').
        slot_alert:
            Optional prominent alert (e.g., XInput slot occupation) (GAM-04).
        osk_active:
            Whether on-screen keyboard (OSK) typing mode is active.
        context_label:
            Optional application context label (e.g., 'Dashboard', 'Game').
        """
        if not self._enabled or self._stopped:
            return

        with self._lock:
            alert_str = str(slot_alert) if slot_alert is not None else None
            ctx_str = str(context_label) if context_label is not None else None
            changed = (
                self._active != bool(active)
                or self._clutch != bool(clutch)
                or self._profile_name != str(profile_name)
                or self._mouse_stick != str(mouse_stick)
                or self._slot_alert != alert_str
                or self._osk_active != bool(osk_active)
                or self._context_label != ctx_str
            )
            self._active = bool(active)
            self._clutch = bool(clutch)
            self._profile_name = str(profile_name)
            self._mouse_stick = str(mouse_stick)
            self._slot_alert = alert_str
            self._osk_active = bool(osk_active)
            self._context_label = ctx_str
            hwnd = self._hwnd

        if changed and hwnd and _user32:
            with contextlib.suppress(Exception):
                _user32.InvalidateRect(hwnd, None, wt.BOOL(True))
                _user32.PostMessageW(hwnd, WM_USER, 0, 0)

    def stop(self) -> None:
        """Close the overlay window and cleanly terminate the background thread.

        Idempotent: safe to call multiple times.
        """
        if not self._enabled:
            return

        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._stop_requested = True
            hwnd = self._hwnd
            thread_id = self._thread_id
            thread = self._thread

        if hwnd and _user32:
            with contextlib.suppress(Exception):
                _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        elif thread_id and _user32:
            with contextlib.suppress(Exception):
                _user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)

        if thread and thread.is_alive():
            thread.join(timeout=2.0)

        with self._lock:
            self._hwnd = None
            self._thread = None
            self._thread_id = None

    def __enter__(self) -> StatusOverlay:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.stop()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.stop()

    def _run_ui_loop(self) -> None:
        """Background thread running the Win32 message pump for the overlay window."""
        hinstance: wt.HINSTANCE | None = None
        class_name = f"XboxControl_Overlay_{os.getpid()}_{id(self)}"

        try:
            if _kernel32:
                self._thread_id = _kernel32.GetCurrentThreadId()
                hinstance = _kernel32.GetModuleHandleW(None)

            def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                if msg == WM_PAINT:
                    self._on_paint(hwnd)
                    return 0
                if msg == WM_ERASEBKGND:
                    return 1
                if msg == WM_MOUSEACTIVATE:
                    return MA_NOACTIVATE
                if msg == WM_USER:
                    if _user32:
                        _user32.InvalidateRect(hwnd, None, wt.BOOL(True))
                    return 0
                if msg == WM_CLOSE:
                    if _user32:
                        _user32.DestroyWindow(hwnd)
                    return 0
                if msg == WM_DESTROY:
                    if _user32:
                        _user32.PostQuitMessage(0)
                    return 0
                if _user32:
                    return int(_user32.DefWindowProcW(hwnd, msg, wparam, lparam))
                return 0

            # Store callback reference on instance to prevent GC eviction
            self._wnd_proc_cb = WNDPROC(_wnd_proc)

            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.style = CS_HREDRAW | CS_VREDRAW
            wc.lpfnWndProc = self._wnd_proc_cb
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = hinstance
            wc.hIcon = None
            wc.hCursor = None
            wc.hbrBackground = None
            wc.lpszMenuName = None
            wc.lpszClassName = class_name
            wc.hIconSm = None

            atom = _user32.RegisterClassExW(ctypes.byref(wc))
            if not atom:
                err = _kernel32.GetLastError() if _kernel32 else 0
                logger.warning("RegisterClassExW failed (error %d)", err)
                self._ready_event.set()
                return

            screen_w = _user32.GetSystemMetrics(0) if _user32 else 1920
            pos_x = self._x if self._x is not None else max(0, screen_w - self._width - 24)
            pos_y = self._y if self._y is not None else 16

            dw_ex_style = (
                WS_EX_TRANSPARENT
                | WS_EX_LAYERED
                | WS_EX_TOPMOST
                | WS_EX_NOACTIVATE
                | WS_EX_TOOLWINDOW
            )

            hwnd = _user32.CreateWindowExW(
                dw_ex_style,
                class_name,
                "XboxControl Status HUD",
                WS_POPUP,
                pos_x,
                pos_y,
                self._width,
                self._height,
                None,
                None,
                hinstance,
                None,
            )

            if not hwnd:
                err = _kernel32.GetLastError() if _kernel32 else 0
                logger.warning("CreateWindowExW failed for StatusOverlay (error %d)", err)
                if _user32 and hinstance:
                    _user32.UnregisterClassW(class_name, hinstance)
                self._ready_event.set()
                return

            with self._lock:
                self._hwnd = hwnd

            # Set transparent colorkey (magenta) and 90% opacity (230/255)
            _user32.SetLayeredWindowAttributes(
                hwnd,
                COLORKEY_REF,
                230,
                LWA_COLORKEY | LWA_ALPHA,
            )

            # Show window without stealing keyboard/mouse focus
            _user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            _user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )

            self._ready_event.set()

            # Win32 message pump
            msg = wt.MSG()
            while not self._stop_requested:
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))

        except Exception:
            logger.exception("Exception in StatusOverlay UI thread")
            self._ready_event.set()
        finally:
            with self._lock:
                cur_hwnd = self._hwnd
                self._hwnd = None

            if cur_hwnd and _user32:
                with contextlib.suppress(Exception):
                    _user32.DestroyWindow(cur_hwnd)

            if _user32 and hinstance:
                with contextlib.suppress(Exception):
                    _user32.UnregisterClassW(class_name, hinstance)

            self._ready_event.set()

    def _on_paint(self, hwnd: int) -> None:
        """Repaint HUD status indicators into the layered window via double-buffered GDI."""
        if not _user32 or not _gdi32:
            return

        ps = PAINTSTRUCT()
        hdc = _user32.BeginPaint(hwnd, ctypes.byref(ps))
        if not hdc:
            return

        try:
            rect = wt.RECT()
            _user32.GetClientRect(hwnd, ctypes.byref(rect))
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w <= 0 or h <= 0:
                return

            mem_dc = _gdi32.CreateCompatibleDC(hdc)
            if not mem_dc:
                return

            mem_bm = _gdi32.CreateCompatibleBitmap(hdc, w, h)
            if not mem_bm:
                _gdi32.DeleteDC(mem_dc)
                return

            old_bm = _gdi32.SelectObject(mem_dc, mem_bm)

            try:
                # 1. Fill entire window rect with transparent colorkey (magenta)
                bg_brush = _gdi32.CreateSolidBrush(COLORKEY_REF)
                _user32.FillRect(mem_dc, ctypes.byref(rect), bg_brush)
                _gdi32.DeleteObject(bg_brush)

                # 2. Draw rounded status pill container
                pill_brush = _gdi32.CreateSolidBrush(PILL_BG_COLOR)
                pill_pen = _gdi32.CreatePen(0, 1, PILL_BORDER_COLOR)
                old_brush = _gdi32.SelectObject(mem_dc, pill_brush)
                old_pen = _gdi32.SelectObject(mem_dc, pill_pen)

                _gdi32.RoundRect(mem_dc, 1, 1, w - 1, h - 1, 16, 16)

                _gdi32.SelectObject(mem_dc, old_brush)
                _gdi32.SelectObject(mem_dc, old_pen)
                _gdi32.DeleteObject(pill_brush)
                _gdi32.DeleteObject(pill_pen)

                # 3. Read current state snapshot under lock
                with self._lock:
                    active = self._active
                    clutch = self._clutch
                    profile = self._profile_name
                    stick = self._mouse_stick
                    slot_alert = self._slot_alert
                    osk_active = self._osk_active
                    context_label = self._context_label

                # 4. Configure font & transparency
                font = _gdi32.CreateFontW(
                    -13,
                    0,
                    0,
                    0,
                    700,
                    0,
                    0,
                    0,
                    1,
                    0,
                    0,
                    5,
                    0,
                    "Segoe UI",
                )
                old_font = _gdi32.SelectObject(mem_dc, font)
                _gdi32.SetBkMode(mem_dc, TRANSPARENT)

                try:
                    cap_text = "[ON]" if active else "[OFF]"
                    cap_color = COLOR_ACTIVE_ON if active else COLOR_ACTIVE_OFF

                    # Truncate profile name gracefully if long
                    prof_text = profile if len(profile) <= 12 else profile[:11] + "…"
                    stick_text = f"Stick: {stick}"
                    clutch_text = "~ Clutch"
                    clutch_color = COLOR_CLUTCH_ON if clutch else COLOR_CLUTCH_OFF
                    sep_text = " | "

                    segments: list[tuple[str, int]] = []
                    segments.append((cap_text, cap_color))

                    if context_label:
                        ctx_display = (
                            context_label
                            if len(context_label) <= 12
                            else context_label[:11] + "…"
                        )
                        ctx_text = f"[{ctx_display}]"
                        segments.append((ctx_text, COLOR_CONTEXT))

                    if osk_active:
                        segments.append(("[OSK]", COLOR_OSK))

                    segments.append((prof_text, COLOR_PROFILE))
                    segments.append((stick_text, COLOR_STICK))
                    segments.append((clutch_text, clutch_color))

                    if slot_alert:
                        segments.append((slot_alert, COLOR_ALERT))

                    def _get_extent(txt: str) -> tuple[int, int]:
                        sz = SIZE()
                        _gdi32.GetTextExtentPoint32W(mem_dc, txt, len(txt), ctypes.byref(sz))
                        return sz.cx, sz.cy

                    w_sep, _ = _get_extent(sep_text)

                    measured: list[tuple[str, int, int]] = []
                    max_h = 0
                    total_w = 0
                    for text, color in segments:
                        w_seg, h_seg = _get_extent(text)
                        measured.append((text, color, w_seg))
                        total_w += w_seg
                        if h_seg > max_h:
                            max_h = h_seg

                    if len(measured) > 1:
                        total_w += w_sep * (len(measured) - 1)

                    cur_x = max(12, (w - total_w) // 2)
                    cur_y = max(2, (h - max_h) // 2)

                    for idx, (text, color, w_seg) in enumerate(measured):
                        _gdi32.SetTextColor(mem_dc, color)
                        _gdi32.TextOutW(mem_dc, cur_x, cur_y, text, len(text))
                        cur_x += w_seg
                        if idx < len(measured) - 1:
                            _gdi32.SetTextColor(mem_dc, COLOR_SEPARATOR)
                            _gdi32.TextOutW(mem_dc, cur_x, cur_y, sep_text, len(sep_text))
                            cur_x += w_sep

                finally:
                    _gdi32.SelectObject(mem_dc, old_font)
                    _gdi32.DeleteObject(font)

                # Transfer rendered buffer to window DC
                _gdi32.BitBlt(hdc, 0, 0, w, h, mem_dc, 0, 0, SRCCOPY)

            finally:
                _gdi32.SelectObject(mem_dc, old_bm)
                _gdi32.DeleteObject(mem_bm)
                _gdi32.DeleteDC(mem_dc)

        finally:
            _user32.EndPaint(hwnd, ctypes.byref(ps))
