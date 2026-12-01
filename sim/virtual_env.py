"""Deterministic virtual clock and strictly headless Win32 harness for simulation."""

from __future__ import annotations

import collections
import contextlib
import ctypes
import ctypes.wintypes as wt
import heapq
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import input_hooks
import main as main_mod
import overlay as overlay_mod

_REAL_SLEEP = time.sleep
_REAL_MONOTONIC = time.monotonic
_REAL_PERF_COUNTER = time.perf_counter


class SimulationStop(KeyboardInterrupt):
    """Raised cleanly to terminate run_mapper when a scenario completes or hits caps."""


@dataclass(order=True)
class _ScheduledEvent:
    run_at: float
    seq: int
    callback: Callable[[], Any]


class VirtualClock:
    """Thread-safe deterministic virtual clock with real-thread yielding and wall-clock caps."""

    def __init__(self, start_time: float = 1000.0, max_wall_seconds: float = 20.0) -> None:
        self._lock = threading.RLock()
        self._now: float = float(start_time)
        self._seq: int = 0
        self._events: list[_ScheduledEvent] = []
        self._max_wall_seconds: float = float(max_wall_seconds)
        self._wall_start: float = _REAL_PERF_COUNTER()
        self._stop_requested: bool = False
        self._stop_reason: str = ""
        self._in_callback: bool = False

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def perf_counter(self) -> float:
        with self._lock:
            return self._now

    def wall_elapsed(self) -> float:
        return _REAL_PERF_COUNTER() - self._wall_start

    def request_stop(self, reason: str = "scenario complete") -> None:
        with self._lock:
            self._stop_requested = True
            self._stop_reason = reason

    @property
    def stop_reason(self) -> str:
        with self._lock:
            return self._stop_reason

    def schedule_at(self, virtual_time: float, callback: Callable[[], Any]) -> None:
        with self._lock:
            self._seq += 1
            heapq.heappush(
                self._events,
                _ScheduledEvent(run_at=float(virtual_time), seq=self._seq, callback=callback),
            )

    def schedule_after(self, delay: float, callback: Callable[[], Any]) -> None:
        with self._lock:
            self.schedule_at(self._now + max(0.0, float(delay)), callback)

    def _drain_due_events(self) -> None:
        while True:
            cb: Callable[[], Any] | None = None
            with self._lock:
                if self._stop_requested:
                    raise SimulationStop(self._stop_reason)
                if self.wall_elapsed() > self._max_wall_seconds:
                    self._stop_requested = True
                    self._stop_reason = f"wall-clock cap exceeded ({self._max_wall_seconds:.1f}s)"
                    raise SimulationStop(self._stop_reason)
                if self._events and self._events[0].run_at <= self._now + 1e-9:
                    ev = heapq.heappop(self._events)
                    cb = ev.callback
            if cb is None:
                break
            cb()

    def advance(self, dt: float) -> float:
        """Advance virtual time by dt, firing due callbacks and yielding via real sleep(0)."""
        dt_val = max(0.0, float(dt))
        with self._lock:
            if self._stop_requested:
                raise SimulationStop(self._stop_reason)
            if self.wall_elapsed() > self._max_wall_seconds:
                self._stop_requested = True
                self._stop_reason = f"wall-clock cap exceeded ({self._max_wall_seconds:.1f}s)"
                raise SimulationStop(self._stop_reason)
            target = self._now + dt_val

        # Step through any intermediate scheduled events in chronological order
        while True:
            next_ev: _ScheduledEvent | None = None
            with self._lock:
                if self._stop_requested:
                    raise SimulationStop(self._stop_reason)
                if self._events and self._events[0].run_at <= target + 1e-9:
                    next_ev = heapq.heappop(self._events)
                    if next_ev.run_at > self._now:
                        self._now = next_ev.run_at
                else:
                    self._now = target
            if next_ev is None:
                break
            next_ev.callback()

        # Always yield OS thread so background worker / fuzzer threads never starve
        _REAL_SLEEP(0)
        return dt_val

    def sleep(self, duration: float) -> None:
        """Virtual sleep replacement that yields via real time.sleep(0)."""
        dur = float(duration)
        if dur <= 0.0:
            _REAL_SLEEP(0)
            return
        self.advance(dur)


class SimulatedHighResTimer:
    """Drop-in replacement for stick_mapper.HighResTimer bound to a VirtualClock."""

    def __init__(
        self,
        clock: VirtualClock,
        hz: float = 125.0,
        max_ticks: int = 200_000,
        dt_overrides: collections.deque[float] | None = None,
    ) -> None:
        self._clock = clock
        self._dt: float = 1.0 / float(hz)
        self._max_ticks: int = int(max_ticks)
        self._dt_overrides = dt_overrides
        self._ticks: int = 0
        self._is_active: bool = False

    def __enter__(self) -> SimulatedHighResTimer:
        self._is_active = True
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._is_active = False

    def reset(self) -> None:
        pass

    def wait(self) -> float:
        self._ticks += 1
        if self._ticks > self._max_ticks:
            self._clock.request_stop(f"hard tick cap reached ({self._max_ticks})")
            raise SimulationStop(self._clock.stop_reason)
        step_dt = self._dt_overrides.popleft() if self._dt_overrides else self._dt
        self._clock.advance(step_dt)
        return step_dt


@dataclass
class ForegroundWindowState:
    hwnd: int = 0x1000
    pid: int = 2000
    exe_name: str = "chrome.exe"
    title: str = "Xbox Cloud Gaming"


@dataclass
class OverlaySnapshot:
    time: float
    active: bool
    clutch: bool
    profile_name: str
    mouse_stick: str
    slot_alert: str | None
    osk_active: bool
    context_label: str | None


class _FakeUser32:
    """Headless Win32 user32 shim — zero desktop hooks, zero visible windows."""

    def __init__(self, env: HeadlessWin32Environment) -> None:
        self._env = env

    def PeekMessageW(self, *_args: Any) -> int:
        return 0

    def SetWindowsHookExW(self, idHook: int, _lpfn: Any, _hmod: Any, _dwThreadId: int) -> int:
        return 0x1111 if idHook == input_hooks.WH_KEYBOARD_LL else 0x2222

    def UnhookWindowsHookEx(self, _hhk: int) -> int:
        return 1

    def CallNextHookEx(self, _hhk: int, _nCode: int, _wParam: int, _lParam: int) -> int:
        return 0

    def RegisterClassExW(self, _lpwcx: Any) -> int:
        return 0x3333

    def UnregisterClassW(self, _cls: Any, _hinst: Any) -> int:
        return 1

    def CreateWindowExW(self, *_args: Any) -> int:
        return 0x4444 if self._env.raw_input_enabled else 0

    def DestroyWindow(self, _hwnd: int) -> int:
        return 1

    def DefWindowProcW(self, _hwnd: Any, _msg: Any, _wParam: Any, _lParam: Any) -> int:
        return 0

    def RegisterRawInputDevices(self, _pRawInputDevices: Any, _uiNumDevices: int, _cbSize: int) -> int:
        return 1 if self._env.raw_input_enabled else 0

    def GetRawInputData(
        self,
        hRawInput: Any,
        _uiCommand: int,
        pData: Any,
        pcbSize: Any,
        _cbSizeHeader: int,
    ) -> int:
        addr = int(hRawInput.value) if hasattr(hRawInput, "value") else int(hRawInput)
        sz = ctypes.sizeof(input_hooks.RAWINPUT)
        if pData is None:
            size_obj = getattr(pcbSize, "_obj", pcbSize)
            size_obj.value = sz
            return 0
        ctypes.memmove(pData, addr, sz)
        return sz

    def GetMessageW(self, *_args: Any) -> int:
        self._env._pump_quit_event.wait(timeout=5.0)
        return 0

    def TranslateMessage(self, _lpMsg: Any) -> int:
        return 0

    def DispatchMessageW(self, _lpMsg: Any) -> int:
        return 0

    def PostThreadMessageW(self, _idThread: int, msg: int, _wParam: int, _lParam: int) -> int:
        if msg == input_hooks.WM_QUIT:
            self._env._pump_quit_event.set()
        return 1

    def SetProcessDpiAwarenessContext(self, _val: Any) -> int:
        return 1

    def SetProcessDPIAware(self) -> int:
        return 1

    def GetForegroundWindow(self) -> int:
        with self._env._lock:
            return self._env._fg.hwnd

    def GetWindowTextLengthW(self, hwnd: int) -> int:
        with self._env._lock:
            if int(hwnd or 0) == self._env._fg.hwnd and self._env._fg.hwnd != 0:
                return len(self._env._fg.title)
            return 0

    def GetWindowTextW(self, hwnd: int, lpString: Any, nMaxCount: int) -> int:
        with self._env._lock:
            if int(hwnd or 0) == self._env._fg.hwnd and self._env._fg.hwnd != 0:
                txt = self._env._fg.title[: max(0, nMaxCount - 1)]
                lpString.value = txt
                return len(txt)
            return 0

    def GetWindowThreadProcessId(self, hwnd: Any, lpdwProcessId: Any) -> int:
        h = int(hwnd.value) if hasattr(hwnd, "value") else int(hwnd or 0)
        with self._env._lock:
            pid = self._env._window_pids.get(h, 0)
            if pid == 0 and h == self._env._fg.hwnd:
                pid = self._env._fg.pid
        out = getattr(lpdwProcessId, "_obj", getattr(lpdwProcessId, "contents", lpdwProcessId))
        out.value = pid
        return 1

    def GetSystemMetrics(self, nIndex: int) -> int:
        with self._env._lock:
            if nIndex == input_hooks.SM_CXSCREEN:
                return self._env.primary_w
            if nIndex == input_hooks.SM_CYSCREEN:
                return self._env.primary_h
            if nIndex == input_hooks.SM_XVIRTUALSCREEN:
                return self._env.virtual_x
            if nIndex == input_hooks.SM_YVIRTUALSCREEN:
                return self._env.virtual_y
            if nIndex == input_hooks.SM_CXVIRTUALSCREEN:
                return self._env.virtual_w
            if nIndex == input_hooks.SM_CYVIRTUALSCREEN:
                return self._env.virtual_h
            return 0

    def MonitorFromPoint(self, pt: wt.POINT, _dwFlags: int) -> int:
        with self._env._lock:
            for idx, (left, top, right, bottom) in enumerate(self._env.monitors, start=1):
                if left <= pt.x < right and top <= pt.y < bottom:
                    return idx
            return 1

    def GetMonitorInfoW(self, hMonitor: Any, lpmi: Any) -> int:
        idx = int(hMonitor or 1) - 1
        with self._env._lock:
            if not (0 <= idx < len(self._env.monitors)):
                return 0
            left, top, right, bottom = self._env.monitors[idx]
        mi = getattr(lpmi, "_obj", getattr(lpmi, "contents", lpmi))
        mi.rcMonitor.left = left
        mi.rcMonitor.top = top
        mi.rcMonitor.right = right
        mi.rcMonitor.bottom = bottom
        mi.rcWork = mi.rcMonitor
        mi.dwFlags = 1 if idx == 0 else 0
        return 1

    def GetCursorPos(self, lpPoint: Any) -> int:
        with self._env._lock:
            pt = getattr(lpPoint, "_obj", getattr(lpPoint, "contents", lpPoint))
            pt.x = self._env.cursor_pt[0]
            pt.y = self._env.cursor_pt[1]
            return 1

    def SetCursorPos(self, x: int, y: int) -> int:
        with self._env._lock:
            self._env.cursor_pt = (int(x), int(y))
            self._env.set_cursor_calls.append((self._env.clock.monotonic(), int(x), int(y)))
            return 1

    def ClipCursor(self, lpRect: Any) -> int:
        with self._env._lock:
            if lpRect is None:
                self._env.clip_rect = None
                self._env.clip_calls.append((self._env.clock.monotonic(), None))
            else:
                rc = getattr(lpRect, "_obj", getattr(lpRect, "contents", lpRect))
                bounds = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                self._env.clip_rect = bounds
                self._env.clip_calls.append((self._env.clock.monotonic(), bounds))
            return 1

    def GetAsyncKeyState(self, _vk: int) -> int:
        raise AssertionError("GetAsyncKeyState must never be called inside simulation")


class _FakeKernel32:
    """Headless Win32 kernel32 shim."""

    def __init__(self, env: HeadlessWin32Environment) -> None:
        self._env = env
        self._last_error: int = 0

    def GetCurrentThreadId(self) -> int:
        return threading.get_ident() & 0xFFFFFFFF

    def GetModuleHandleW(self, _name: Any) -> int:
        return 0x400000

    def GetLastError(self) -> int:
        return self._last_error

    def SetConsoleCtrlHandler(self, _handler: Any, _add: Any) -> int:
        return 1

    def OpenProcess(self, _access: int, _inherit: bool, pid: int) -> int:
        with self._env._lock:
            if pid in self._env._pid_exes or pid == self._env._fg.pid:
                return int(pid) + 10_000
            return 0

    def QueryFullProcessImageNameW(
        self,
        hProcess: int,
        _flags: int,
        lpExeName: Any,
        lpdwSize: Any,
    ) -> int:
        pid = int(hProcess) - 10_000
        with self._env._lock:
            exe = self._env._pid_exes.get(pid)
            if exe is None and pid == self._env._fg.pid:
                exe = self._env._fg.exe_name
        if not exe:
            return 0
        full = f"C:\\Program Files\\Simulated\\{exe}"
        lpExeName.value = full
        sz = getattr(lpdwSize, "_obj", getattr(lpdwSize, "contents", lpdwSize))
        sz.value = len(full)
        return 1

    def CloseHandle(self, _handle: int) -> int:
        return 1

    def GetSystemDirectoryW(self, buf: Any, _size: int) -> int:
        val = r"C:\Windows\System32"
        buf.value = val
        return len(val)


class HeadlessWin32Environment:
    """Isolated headless Win32 OS simulation wired to VirtualClock."""

    def __init__(
        self,
        clock: VirtualClock,
        *,
        raw_input_enabled: bool = True,
        monitors: list[tuple[int, int, int, int]] | None = None,
    ) -> None:
        self.clock = clock
        self.raw_input_enabled = raw_input_enabled
        self._lock = threading.RLock()
        self._pump_quit_event = threading.Event()

        self.monitors = monitors or [(0, 0, 1920, 1080)]
        self.primary_w = self.monitors[0][2] - self.monitors[0][0]
        self.primary_h = self.monitors[0][3] - self.monitors[0][1]
        self.virtual_x = min(m[0] for m in self.monitors)
        self.virtual_y = min(m[1] for m in self.monitors)
        self.virtual_w = max(m[2] for m in self.monitors) - self.virtual_x
        self.virtual_h = max(m[3] for m in self.monitors) - self.virtual_y

        self._fg = ForegroundWindowState()
        self._pid_exes: dict[int, str] = {2000: "chrome.exe"}
        self._window_pids: dict[int, int] = {0x1000: 2000}
        self.cursor_pt: tuple[int, int] = (self.primary_w // 2, self.primary_h // 2)
        self.clip_rect: tuple[int, int, int, int] | None = None
        self.set_cursor_calls: list[tuple[float, int, int]] = []
        self.clip_calls: list[tuple[float, tuple[int, int, int, int] | None]] = []

        self.slot0_occupied: bool = False
        self.dt_overrides: collections.deque[float] = collections.deque()
        self.overlay_history: list[OverlaySnapshot] = []
        self.active_hooks: input_hooks.InputHooks | None = None
        self.fake_user32 = _FakeUser32(self)
        self.fake_kernel32 = _FakeKernel32(self)

    def set_foreground(
        self,
        *,
        hwnd: int,
        pid: int,
        exe_name: str,
        title: str,
    ) -> None:
        with self._lock:
            self._fg = ForegroundWindowState(
                hwnd=hwnd,
                pid=pid,
                exe_name=exe_name,
                title=title,
            )
            if pid > 0 and exe_name:
                self._pid_exes[pid] = exe_name
            if hwnd != 0 and pid > 0:
                self._window_pids[hwnd] = pid

    def set_foreground_hwnd(self, hwnd: int) -> None:
        with self._lock:
            self._fg.hwnd = hwnd

    def inject_key(
        self,
        vk: int,
        *,
        down: bool,
        alt: bool = False,
        injected: bool = False,
    ) -> int:
        hooks = self.active_hooks
        if hooks is None:
            return 0
        kbd = input_hooks.KBDLLHOOKSTRUCT()
        kbd.vkCode = vk
        flags = 0
        if not down:
            flags |= input_hooks.LLKHF_UP
        if alt:
            flags |= input_hooks.LLKHF_ALTDOWN
        if injected:
            flags |= input_hooks.LLKHF_INJECTED
        kbd.flags = flags
        msg = input_hooks.WM_KEYDOWN if down else input_hooks.WM_KEYUP
        if alt and vk == input_hooks.VK_TAB and down:
            msg = input_hooks.WM_SYSKEYDOWN
        return hooks._keyboard_ll_proc(0, msg, ctypes.addressof(kbd))

    def tap_key(self, vk: int, hold_sec: float = 0.048) -> None:
        self.inject_key(vk, down=True)
        self.clock.schedule_after(hold_sec, lambda: self.inject_key(vk, down=False))

    def inject_mouse_button(self, button: str, *, down: bool) -> int:
        hooks = self.active_hooks
        if hooks is None:
            return 0
        ms = input_hooks.MSLLHOOKSTRUCT()
        ms.flags = 0
        with self._lock:
            ms.pt.x, ms.pt.y = self.cursor_pt
        btn_map_down = {
            "left": input_hooks.WM_LBUTTONDOWN,
            "right": input_hooks.WM_RBUTTONDOWN,
            "middle": input_hooks.WM_MBUTTONDOWN,
            "x1": input_hooks.WM_XBUTTONDOWN,
            "x2": input_hooks.WM_XBUTTONDOWN,
        }
        btn_map_up = {
            "left": input_hooks.WM_LBUTTONUP,
            "right": input_hooks.WM_RBUTTONUP,
            "middle": input_hooks.WM_MBUTTONUP,
            "x1": input_hooks.WM_XBUTTONUP,
            "x2": input_hooks.WM_XBUTTONUP,
        }
        if button == "x1":
            ms.mouseData = input_hooks.XBUTTON1 << 16
        elif button == "x2":
            ms.mouseData = input_hooks.XBUTTON2 << 16
        msg = btn_map_down[button] if down else btn_map_up[button]
        return hooks._mouse_ll_proc(0, msg, ctypes.addressof(ms))

    def inject_mouse_wheel(self, delta: int) -> int:
        hooks = self.active_hooks
        if hooks is None:
            return 0
        ms = input_hooks.MSLLHOOKSTRUCT()
        ms.flags = 0
        with self._lock:
            ms.pt.x, ms.pt.y = self.cursor_pt
        hiword = delta & 0xFFFF
        ms.mouseData = hiword << 16
        return hooks._mouse_ll_proc(0, input_hooks.WM_MOUSEWHEEL, ctypes.addressof(ms))

    def inject_raw_mouse(self, dx: int, dy: int) -> None:
        hooks = self.active_hooks
        if hooks is None:
            return
        raw = input_hooks.RAWINPUT()
        raw.header.dwType = input_hooks.RIM_TYPEMOUSE
        raw.header.dwSize = ctypes.sizeof(input_hooks.RAWINPUT)
        raw.data.mouse.usFlags = input_hooks.MOUSE_MOVE_RELATIVE
        raw.data.mouse.lLastX = dx
        raw.data.mouse.lLastY = dy
        hooks._raw_input_wnd_proc(
            hooks._raw_hwnd or 0x4444,
            input_hooks.WM_INPUT,
            0,
            ctypes.addressof(raw),
        )

    def inject_absolute_raw_mouse(
        self,
        norm_x: int,
        norm_y: int,
        *,
        virtual_desktop: bool = False,
    ) -> None:
        hooks = self.active_hooks
        if hooks is None:
            return
        raw = input_hooks.RAWINPUT()
        raw.header.dwType = input_hooks.RIM_TYPEMOUSE
        raw.header.dwSize = ctypes.sizeof(input_hooks.RAWINPUT)
        flags = input_hooks.MOUSE_MOVE_ABSOLUTE
        if virtual_desktop:
            flags |= input_hooks.MOUSE_VIRTUAL_DESKTOP
        raw.data.mouse.usFlags = flags
        raw.data.mouse.lLastX = norm_x
        raw.data.mouse.lLastY = norm_y
        hooks._raw_input_wnd_proc(
            hooks._raw_hwnd or 0x4444,
            input_hooks.WM_INPUT,
            0,
            ctypes.addressof(raw),
        )

    def inject_touchpad_mousemove(self, dx: int, dy: int) -> int:
        """Synthesize Precision Touchpad WM_MOUSEMOVE offset from current center."""
        hooks = self.active_hooks
        if hooks is None:
            return 0
        ms = input_hooks.MSLLHOOKSTRUCT()
        ms.flags = 0
        with self._lock:
            cx, cy = hooks._center_pt or self.cursor_pt
        ms.pt.x = cx + dx
        ms.pt.y = cy + dy
        return hooks._mouse_ll_proc(0, input_hooks.WM_MOUSEMOVE, ctypes.addressof(ms))

    def drain_worker(self, timeout_wall: float = 1.0) -> None:
        """Wait briefly for InputHooks._worker_thread to complete queued tasks."""
        hooks = self.active_hooks
        if hooks is not None and hooks._worker_thread is not None and hooks._worker_thread.is_alive():
            deadline = _REAL_PERF_COUNTER() + timeout_wall
            while not hooks._work_queue.empty() and _REAL_PERF_COUNTER() < deadline:
                _REAL_SLEEP(0.0005)
            hooks.process_pending_actions()

    @contextlib.contextmanager
    def patch_runtime(
        self,
        *,
        gamepad_factory: Callable[[], Any],
        report_hz: int = 125,
        max_ticks: int = 200_000,
    ) -> Any:
        """Context manager patching Win32, clocks, timer, overlay, and vgamepad headlessly."""
        input_hooks._PROC_NAME_CACHE.clear()
        orig_hooks_cls = main_mod.InputHookManager
        env = self

        class _TrackedInputHooks(orig_hooks_cls):  # type: ignore[valid-type,misc]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                env.active_hooks = self

            def start(self) -> None:
                env._pump_quit_event.clear()
                super().start()

            def stop(self) -> None:
                env._pump_quit_event.set()
                super().stop()
                if env.active_hooks is self:
                    env.active_hooks = None

        orig_overlay_update = overlay_mod.StatusOverlay.update

        def _fake_overlay_start(ov_self: overlay_mod.StatusOverlay) -> None:
            ov_self._ready_event.set()

        def _tracked_overlay_update(
            ov_self: overlay_mod.StatusOverlay,
            *,
            active: bool,
            clutch: bool,
            profile_name: str,
            mouse_stick: str,
            slot_alert: str | None = None,
            osk_active: bool = False,
            context_label: str | None = None,
        ) -> None:
            orig_overlay_update(
                ov_self,
                active=active,
                clutch=clutch,
                profile_name=profile_name,
                mouse_stick=mouse_stick,
                slot_alert=slot_alert,
                osk_active=osk_active,
                context_label=context_label,
            )
            env.overlay_history.append(
                OverlaySnapshot(
                    time=env.clock.monotonic(),
                    active=bool(active),
                    clutch=bool(clutch),
                    profile_name=str(profile_name),
                    mouse_stick=str(mouse_stick),
                    slot_alert=str(slot_alert) if slot_alert is not None else None,
                    osk_active=bool(osk_active),
                    context_label=str(context_label) if context_label is not None else None,
                )
            )

        from unittest.mock import patch

        with (
            patch.object(time, "sleep", side_effect=self.clock.sleep),
            patch.object(time, "monotonic", side_effect=self.clock.monotonic),
            patch.object(time, "perf_counter", side_effect=self.clock.perf_counter),
            patch.object(input_hooks, "_user32", self.fake_user32),
            patch.object(input_hooks, "_kernel32", self.fake_kernel32),
            patch.object(main_mod, "_user32", self.fake_user32),
            patch.object(main_mod, "_kernel32", self.fake_kernel32),
            patch.object(main_mod, "InputHookManager", _TrackedInputHooks),
            patch.object(
                main_mod,
                "HighResTimer",
                side_effect=lambda hz=report_hz: SimulatedHighResTimer(
                    self.clock,
                    hz=hz,
                    max_ticks=max_ticks,
                    dt_overrides=self.dt_overrides,
                ),
            ),
            patch.object(main_mod, "verify_system_requirements", return_value=True),
            patch.object(
                main_mod,
                "check_xinput_slot_occupied",
                side_effect=lambda _idx=0: self.slot0_occupied,
            ),
            patch.object(main_mod, "is_admin", return_value=False),
            patch("vgamepad.VX360Gamepad", side_effect=gamepad_factory),
            patch.object(overlay_mod.StatusOverlay, "_run_ui_loop", _fake_overlay_start),
            patch.object(overlay_mod.StatusOverlay, "update", _tracked_overlay_update),
        ):
            try:
                yield self
            finally:
                self._pump_quit_event.set()
                input_hooks._PROC_NAME_CACHE.clear()
