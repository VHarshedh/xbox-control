"""Comprehensive verification suite for UI-01 through UI-08 issues.

Verifies:
- UI-01: hooks.activate() initialization and main.py --active wiring
- UI-02: F7 swallowed when browser is in foreground (Caret Browsing prevention)
- UI-03: Low-level hook callbacks O(1) / non-blocking (LowLevelHooksTimeout safety)
- UI-04: Raw Input (WM_INPUT) deltas integrated without multi-monitor DPI drift
- UI-05: MIN_BUTTON_HOLD_TICKS = 10 (40ms floor) and --report-hz CLI flag
- UI-06: Non-blocking idle wake state machine restricted to whitelisted browsers
- UI-07: StatusOverlay initialization, updates, and --no-hud CLI flag
- UI-08: WM_MOUSEHWHEEL ignored and ~ clutch release foreground verification
"""

from __future__ import annotations

import ctypes
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import vgamepad as vg

import input_hooks
import main
from input_hooks import (
    KBDLLHOOKSTRUCT,
    MSLLHOOKSTRUCT,
    RAWINPUT,
    RAWINPUTDEVICE,
    RAWINPUTHEADER,
    RAWMOUSE,
    SM_CXSCREEN,
    SM_CXVIRTUALSCREEN,
    SM_CYSCREEN,
    SM_CYVIRTUALSCREEN,
    VK_F7,
    VK_F8,
    VK_OEM_3,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_MOUSEHWHEEL,
    WM_MOUSEMOVE,
    WM_MOUSEWHEEL,
    InputHooks,
)
from main import (
    STICK_DEADBAND,
    WHITELISTED_BROWSER_EXES,
    parse_args,
    run_mapper,
)
from overlay import (
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    WS_POPUP,
    StatusOverlay,
)
from profiles import MIN_BUTTON_HOLD_TICKS

# ── UI-01 Verification ───────────────────────────────────────────────────


class TestUI01CursorActivation:
    """UI-01: hooks.activate() encapsulates centering, clipping, and hwnd/pid capture."""

    def test_hooks_activate_method_initialization(self) -> None:
        """hooks.activate() sets _active=True, captures target window, and centers cursor."""
        hooks = InputHooks()
        assert hooks.active is False
        assert hooks._center_pt is None

        def fake_metrics(idx: int) -> int:
            if idx in (SM_CXSCREEN, SM_CXVIRTUALSCREEN):
                return 1920
            if idx in (SM_CYSCREEN, SM_CYVIRTUALSCREEN):
                return 1080
            return 0

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=1234),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId") as mock_pid,
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
            patch.object(input_hooks._user32, "GetCursorPos") as mock_get_cur,
            patch.object(input_hooks._user32, "SetCursorPos", return_value=True) as mock_set_cur,
            patch.object(input_hooks._user32, "ClipCursor", return_value=True) as mock_clip,
            patch.object(input_hooks._user32, "GetSystemMetrics", side_effect=fake_metrics),
        ):

            def fake_pid(hwnd: Any, pid_ref: Any) -> int:
                getattr(pid_ref, "_obj", pid_ref).value = 5678
                return 1

            mock_pid.side_effect = fake_pid

            def fake_cur_pos(pt_ref: Any) -> int:
                pt = getattr(pt_ref, "_obj", pt_ref)
                pt.x = 960
                pt.y = 540
                return 1

            mock_get_cur.side_effect = fake_cur_pos

            hooks.activate()

            assert hooks.active is True
            assert hooks._target_hwnd == 1234
            assert hooks._target_pid == 5678
            assert hooks._center_pt is not None
            assert hooks._center_pt == (960, 540)
            mock_set_cur.assert_called()
            mock_clip.assert_called()

    def test_main_active_flag_invokes_hooks_activate(self) -> None:
        """Launching main.py with --active invokes hooks.activate() on startup."""
        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad"),
            patch("main.InputHookManager") as mock_hooks_cls,
            patch("main.HighResTimer") as mock_timer,
            patch("main.StatusOverlay"),
        ):
            hooks_inst = mock_hooks_cls.return_value
            hooks_inst.activate = MagicMock()
            hooks_inst.is_healthy = True
            hooks_inst.active = True
            hooks_inst.consume_wake_pulse.return_value = False
            hooks_inst.consume_profile_cycle.return_value = False
            hooks_inst.check_foreground_window.return_value = True
            hooks_inst.consume_mouse_delta.return_value = (0, 0)
            hooks_inst.get_keys_pressed.return_value = set()
            hooks_inst.get_mouse_buttons.return_value = (False, False, False, False, False)
            hooks_inst.consume_wheel_delta.return_value = 0

            timer_inst = mock_timer.return_value
            timer_inst.wait.side_effect = KeyboardInterrupt

            ret = run_mapper(["--active", "--profile", "Shooter"])
            assert ret == 0
            hooks_inst.activate.assert_called_once()


# ── UI-02 Verification ───────────────────────────────────────────────────


class TestUI02CaretBrowsingF7Swallowing:
    """UI-02: F7 swallowed when browser is in foreground (Caret Browsing modal prevention)."""

    def test_f7_swallowed_when_browser_in_foreground(self) -> None:
        """When inactive, F7 returns 1 (swallowed) if Chrome/Edge/Brave is in foreground."""
        hooks = InputHooks()
        hooks._active = False

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F7
        kbd.flags = 0

        def set_browser_pid(hwnd: Any, pid_ref: Any) -> int:
            getattr(pid_ref, "_obj", pid_ref).value = 1111
            return 1

        for browser in ("chrome.exe", "msedge.exe", "brave.exe"):
            with (
                patch.object(input_hooks._user32, "GetForegroundWindow", return_value=9999),
                patch.object(
                    input_hooks._user32, "GetWindowThreadProcessId", side_effect=set_browser_pid
                ),
                patch("input_hooks.get_process_image_name", return_value=browser),
                patch.object(input_hooks._user32, "CallNextHookEx") as mock_call_next,
            ):
                hooks.refresh_foreground_cache()
                res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
                assert res == 1, f"F7 was not swallowed for browser: {browser}"
                mock_call_next.assert_not_called()
                assert hooks.consume_wake_pulse() is True

                # Keyup also swallowed
                res_up = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
                assert res_up == 1

    def test_f7_passed_through_when_non_browser_in_foreground(self) -> None:
        """When inactive, F7 passes through to CallNextHookEx if foreground is not a browser."""
        hooks = InputHooks()
        hooks._active = False

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F7
        kbd.flags = 0

        def set_non_browser_pid(hwnd: Any, pid_ref: Any) -> int:
            getattr(pid_ref, "_obj", pid_ref).value = 2222
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=8888),
            patch.object(
                input_hooks._user32, "GetWindowThreadProcessId", side_effect=set_non_browser_pid
            ),
            patch("input_hooks.get_process_image_name", return_value="notepad.exe"),
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=42) as mock_call_next,
        ):
            hooks.refresh_foreground_cache()
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 42
            mock_call_next.assert_called_once()
            assert hooks.consume_wake_pulse() is True

            res_up = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
            assert res_up == 42


# ── UI-03 Verification ───────────────────────────────────────────────────


class TestUI03NonBlockingO1Callbacks:
    """UI-03: LowLevelHooksTimeout safety - callbacks must be strictly O(1) / non-blocking."""

    def test_hook_callbacks_do_not_call_blocking_win32_synchronously(self) -> None:
        """_keyboard_ll_proc offloads SetCursorPos / ClipCursor to worker dispatcher."""
        hooks = InputHooks(allow_any_window=True)
        hooks._active = False

        mock_worker = MagicMock()
        mock_worker.is_alive.return_value = True
        hooks._worker_thread = mock_worker

        kbd_f8 = KBDLLHOOKSTRUCT(vkCode=VK_F8, flags=0)

        with (
            patch.object(input_hooks._user32, "SetCursorPos") as mock_set_cur,
            patch.object(input_hooks._user32, "ClipCursor") as mock_clip,
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=123),
            patch.object(input_hooks._user32, "GetSystemMetrics", return_value=1920),
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=42),
        ):
            # Press F8 to trigger activate: F8 is passed to next hook, centering offloaded to worker
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_f8))
            assert res == 42

            # Crucial: blocking calls were dispatched to the worker queue, not executed synchronously!
            mock_set_cur.assert_not_called()
            mock_clip.assert_not_called()
            assert hooks._work_queue.qsize() >= 1

    def test_callback_execution_time_is_sub_millisecond(self) -> None:
        """1000 simulated hook calls execute well under 1ms per call."""
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = 0x41  # 'A'
        kbd.flags = 0

        start = time.perf_counter()
        for _ in range(1000):
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        elapsed = time.perf_counter() - start

        # 1000 calls should take less than 100ms total (< 0.1ms per call)
        assert elapsed < 0.100, f"Hook callbacks took {elapsed:.4f}s for 1000 calls"


# ── UI-04 Verification ───────────────────────────────────────────────────


class TestUI04RawInputNoDpiDrift:
    """UI-04: Raw Input deltas integrated without multi-monitor DPI drift."""

    def test_raw_input_delta_accumulation_and_consumption(self) -> None:
        """Raw Input relative hardware deltas accumulate into consume_mouse_delta()."""
        hooks = InputHooks()
        hooks._active = True

        # Simulate hardware raw input events
        hooks._record_raw_mouse_delta(15, -7)
        hooks._record_raw_mouse_delta(-5, 12)

        dx, dy = hooks.consume_mouse_delta()
        assert dx == 10
        assert dy == 5
        # Consumption resets atomically
        assert hooks.consume_mouse_delta() == (0, 0)

    def test_wh_mouse_ll_swallows_movement_without_delta_drift(self) -> None:
        """WH_MOUSE_LL swallows pointer movement without generating phantom deltas."""
        hooks = InputHooks()
        hooks._active = True
        hooks._raw_input_registered = True
        hooks._last_raw_input_time = time.monotonic()
        hooks._center_pt = (960, 540)

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0
        ms.pt.x = 1000  # Offset by +40px from center
        ms.pt.y = 540

        res = hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms))
        assert res == 1  # Swallowed

        # Movement delta must be 0 because delta collection is handled by Raw Input
        dx, dy = hooks.consume_mouse_delta()
        assert dx == 0
        assert dy == 0

    def test_rawinput_struct_layouts(self) -> None:
        """Verify Win32 RAWINPUT structural sizes and field offsets."""
        is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
        assert ctypes.sizeof(RAWINPUTHEADER) == (24 if is_64bit else 16)
        assert ctypes.sizeof(RAWMOUSE) == 24
        assert ctypes.sizeof(RAWINPUT) == (48 if is_64bit else 40)
        assert ctypes.sizeof(RAWINPUTDEVICE) == (16 if is_64bit else 12)
        assert RAWMOUSE.lLastX.offset == 12
        assert RAWMOUSE.lLastY.offset == 16

    def test_absolute_mouse_delta_conversion_and_baseline_reset(self) -> None:
        """Absolute Raw Input coordinates convert to relative deltas without initial jump."""
        hooks = InputHooks()
        hooks._active = True

        # First absolute sample establishes baseline only (0 delta)
        hooks._record_absolute_mouse_pos(500, 400)
        assert hooks.consume_mouse_delta() == (0, 0)

        # Subsequent absolute samples produce relative deltas
        hooks._record_absolute_mouse_pos(525, 390)
        hooks._record_absolute_mouse_pos(535, 395)
        assert hooks.consume_mouse_delta() == (35, -5)

        # Deactivation resets baseline so re-activation doesn't jump
        hooks.deactivate()
        hooks._active = True
        hooks._record_absolute_mouse_pos(100, 100)
        assert hooks.consume_mouse_delta() == (0, 0)


# ── UI-05 Verification ───────────────────────────────────────────────────


class TestUI05TimingAndReportRate:
    """UI-05: MIN_BUTTON_HOLD_TICKS = 10 and --report-hz CLI configuration."""

    def test_min_button_hold_ticks_constant_value(self) -> None:
        """MIN_BUTTON_HOLD_TICKS is raised to 10 for 40ms WebRTC frame reliability."""
        assert MIN_BUTTON_HOLD_TICKS == 10

    def test_cli_report_hz_arguments(self) -> None:
        """--report-hz flag supports choices 125, 250 with default 125."""
        args_default = parse_args([])
        assert args_default.report_hz == 125

        args_125 = parse_args(["--report-hz", "125"])
        assert args_125.report_hz == 125

        args_250 = parse_args(["--report-hz", "250"])
        assert args_250.report_hz == 250

        with pytest.raises(SystemExit):
            parse_args(["--report-hz", "500"])

    def test_report_hz_configures_high_res_timer(self) -> None:
        """run_mapper initializes HighResTimer with the specified report-hz."""
        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad"),
            patch("main.InputHookManager") as mock_hooks_cls,
            patch("main.HighResTimer") as mock_timer_cls,
            patch("main.StatusOverlay"),
        ):
            hooks_inst = mock_hooks_cls.return_value
            hooks_inst.is_healthy = True
            hooks_inst.active = True
            hooks_inst.consume_wake_pulse.return_value = False
            hooks_inst.consume_profile_cycle.return_value = False
            hooks_inst.check_foreground_window.return_value = True
            hooks_inst.consume_mouse_delta.return_value = (0, 0)
            hooks_inst.get_keys_pressed.return_value = set()
            hooks_inst.get_mouse_buttons.return_value = (False, False, False, False, False)
            hooks_inst.consume_wheel_delta.return_value = 0

            timer_inst = mock_timer_cls.return_value
            timer_inst.wait.side_effect = KeyboardInterrupt

            ret = run_mapper(["--report-hz", "250", "--profile", "Shooter"])
            assert ret == 0
            mock_timer_cls.assert_called_with(250)

    def test_stick_deadband_suppresses_sub_32_unit_changes(self) -> None:
        """STICK_DEADBAND = 32 suppresses redundant ViGEmBus USB updates for stick jitter."""
        assert STICK_DEADBAND == 32


# ── UI-06 Verification ───────────────────────────────────────────────────


class TestUI06IdleWakeStateMachine:
    """UI-06: Non-blocking idle wake state machine restricted to whitelisted browsers."""

    def test_whitelisted_browser_set(self) -> None:
        """Browser whitelist includes Chrome, Edge, Brave, and Xbox App."""
        expected = {"chrome.exe", "msedge.exe", "brave.exe", "xboxpcapp.exe"}
        assert frozenset(expected) == WHITELISTED_BROWSER_EXES

    def test_idle_wake_suppressed_for_non_browser_foreground(self) -> None:
        """When notepad.exe is focused, idle timeout does NOT pulse the controller."""

        def set_notepad_pid(hwnd: Any, pid_ref: Any) -> int:
            getattr(pid_ref, "_obj", pid_ref).value = 4321
            return 1

        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad") as mock_pad_cls,
            patch("main.InputHookManager") as mock_hooks,
            patch("main.HighResTimer"),
            patch("main.get_process_image_name", return_value="notepad.exe"),
            patch.object(main._user32, "GetForegroundWindow", return_value=5000),
            patch.object(main._user32, "GetWindowThreadProcessId", side_effect=set_notepad_pid),
            patch("main.StatusOverlay"),
        ):
            pad_instance = mock_pad_cls.return_value
            hooks_inst = mock_hooks.return_value
            hooks_inst.active = False
            hooks_inst.is_healthy = True
            hooks_inst.consume_wake_pulse.return_value = False

            loop_count = 0

            def fake_sleep(duration: float) -> None:
                nonlocal loop_count
                loop_count += 1
                if loop_count > 3:
                    raise KeyboardInterrupt

            with patch("time.sleep", side_effect=fake_sleep), patch("time.monotonic") as mock_mono:
                # 3.5 seconds elapse (past IDLE_WAKE_INTERVAL_SEC 2.0s)
                mock_mono.side_effect = [0.0, 0.0, 3.5, 3.5, 4.0, 4.0]
                ret = run_mapper(["--profile", "Shooter"])
                assert ret == 0

            # Press button must NOT have been called for non-browser!
            press_calls = [
                c
                for c in pad_instance.press_button.call_args_list
                if c == ((), {"button": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB})
            ]
            assert len(press_calls) == 0

    def test_idle_wake_emitted_for_whitelisted_browser(self) -> None:
        """When chrome.exe is focused, idle timeout pulses LEFT_THUMB cleanly."""

        def set_chrome_pid(hwnd: Any, pid_ref: Any) -> int:
            getattr(pid_ref, "_obj", pid_ref).value = 7777
            return 1

        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad") as mock_pad_cls,
            patch("main.InputHookManager") as mock_hooks,
            patch("main.HighResTimer"),
            patch("main.get_process_image_name", return_value="chrome.exe"),
            patch.object(main._user32, "GetForegroundWindow", return_value=6000),
            patch.object(main._user32, "GetWindowThreadProcessId", side_effect=set_chrome_pid),
            patch("main.StatusOverlay"),
        ):
            pad_instance = mock_pad_cls.return_value
            hooks_inst = mock_hooks.return_value
            hooks_inst.active = False
            hooks_inst.is_healthy = True
            hooks_inst.consume_wake_pulse.return_value = False

            loop_count = 0

            def fake_sleep(duration: float) -> None:
                nonlocal loop_count
                loop_count += 1
                if loop_count > 3:
                    raise KeyboardInterrupt

            with patch("time.sleep", side_effect=fake_sleep), patch("time.monotonic") as mock_mono:
                mock_mono.side_effect = [0.0, 0.0, 2.5, 2.6, 5.0, 5.0]
                ret = run_mapper(["--profile", "Shooter"])
                assert ret == 0

            press_calls = [
                c
                for c in pad_instance.press_button.call_args_list
                if c == ((), {"button": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB})
            ]
            assert len(press_calls) >= 1


# ── UI-07 Verification ───────────────────────────────────────────────────


class TestUI07StatusOverlayHUD:
    """UI-07: StatusOverlay HUD initialization, updates, and --no-hud CLI flag."""

    def test_overlay_window_styles(self) -> None:
        """Status overlay uses non-activating click-through styles."""
        assert WS_POPUP == 0x80000000
        assert WS_EX_TOPMOST == 0x00000008
        assert WS_EX_TRANSPARENT == 0x00000020
        assert WS_EX_LAYERED == 0x00080000
        assert WS_EX_NOACTIVATE == 0x08000000
        assert WS_EX_TOOLWINDOW == 0x00000080

    def test_overlay_disabled_methods_are_no_ops(self) -> None:
        """When enabled=False, StatusOverlay methods are safe no-ops."""
        overlay = StatusOverlay(enabled=False)
        assert overlay.enabled is False
        assert overlay.hwnd is None
        overlay.update(active=True, clutch=False, profile_name="Shooter", mouse_stick="RS")
        overlay.stop()

    def test_no_hud_cli_flag(self) -> None:
        """--no-hud flag is parsed and passed to StatusOverlay."""
        args_default = parse_args([])
        assert args_default.no_hud is False

        args_no_hud = parse_args(["--no-hud"])
        assert args_no_hud.no_hud is True

    def test_main_initializes_and_updates_status_overlay(self) -> None:
        """main.py instantiates StatusOverlay and calls update() on state changes."""
        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad"),
            patch("main.InputHookManager") as mock_hooks,
            patch("main.HighResTimer") as mock_timer,
            patch("main.StatusOverlay") as mock_overlay_cls,
        ):
            overlay_inst = mock_overlay_cls.return_value
            hooks_inst = mock_hooks.return_value
            hooks_inst.is_healthy = True
            hooks_inst.active = True
            hooks_inst.consume_wake_pulse.return_value = False

            timer_inst = mock_timer.return_value
            timer_inst.wait.side_effect = KeyboardInterrupt

            ret = run_mapper(["--profile", "Shooter"])
            assert ret == 0
            mock_overlay_cls.assert_called_with(enabled=True)
            overlay_inst.update.assert_called()
            overlay_inst.stop.assert_called()


# ── UI-08 Verification ───────────────────────────────────────────────────


class TestUI08MouseHWheelAndClutchFocus:
    """UI-08: WM_MOUSEHWHEEL ignored and ~ clutch release verifies foreground focus."""

    def test_wm_mousehwheel_ignored_without_wheel_delta(self) -> None:
        """Horizontal wheel scroll (WM_MOUSEHWHEEL) does not accumulate into wheel delta."""
        hooks = InputHooks()
        hooks._active = True

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0
        ms.mouseData = 120 << 16

        res = hooks._mouse_ll_proc(0, WM_MOUSEHWHEEL, ctypes.addressof(ms))
        assert res == 1
        assert hooks.consume_wheel_delta() == 0

        # Contrast with vertical wheel (WM_MOUSEWHEEL)
        res_v = hooks._mouse_ll_proc(0, WM_MOUSEWHEEL, ctypes.addressof(ms))
        assert res_v == 1
        assert hooks.consume_wheel_delta() == 120

    def test_clutch_release_auto_deactivates_if_focus_lost(self) -> None:
        """Releasing ~ when focus shifted to another app deactivates capture without re-clipping."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 1000
        hooks._target_pid = 2000
        hooks._center_pt = (960, 540)
        hooks._clutch_active = True
        hooks._clutch_held = True

        kbd_up = KBDLLHOOKSTRUCT(vkCode=VK_OEM_3, flags=0)

        # Focus shifted to explorer.exe (hwnd 8888, pid 9999)
        def fake_proc_name(pid: int) -> str:
            if pid == 2000:
                return "chrome.exe"
            return "explorer.exe"

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=8888),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId") as mock_pid,
            patch("input_hooks.get_process_image_name", side_effect=fake_proc_name),
            patch.object(input_hooks._user32, "SetCursorPos") as mock_set_cursor,
            patch.object(input_hooks._user32, "ClipCursor"),
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=42),
        ):

            def fake_pid(hwnd: Any, pid_ref: Any) -> int:
                getattr(pid_ref, "_obj", pid_ref).value = 9999
                return 1

            mock_pid.side_effect = fake_pid

            hooks.refresh_foreground_cache()
            res = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_up))
            hooks.process_pending_actions()
            assert res == 42
            assert hooks.active is False  # Auto-deactivated!
            assert hooks.clutch_active is False
            mock_set_cursor.assert_not_called()  # Did NOT re-center!

    def test_clutch_release_restores_capture_if_target_retains_focus(self) -> None:
        """Releasing ~ when target window still has focus re-centers and re-clips cursor."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 1000
        hooks._target_pid = 2000
        hooks._center_pt = (960, 540)
        hooks._monitor_rc = None
        hooks._clutch_active = True
        hooks._clutch_held = True

        kbd_up = KBDLLHOOKSTRUCT(vkCode=VK_OEM_3, flags=0)

        mock_worker = MagicMock()
        mock_worker.is_alive.return_value = True
        hooks._worker_thread = mock_worker

        # Target window still retains focus
        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=1000),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId") as mock_pid,
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
        ):

            def fake_pid(hwnd: Any, pid_ref: Any) -> int:
                getattr(pid_ref, "_obj", pid_ref).value = 2000
                return 1

            mock_pid.side_effect = fake_pid

            res = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_up))
            assert res == 1  # Swallowed!
            assert hooks.active is True  # Still active!
            assert hooks.clutch_active is False
            assert hooks._work_queue.qsize() >= 1  # Re-centering dispatched!
