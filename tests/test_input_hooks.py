"""Unit tests for input_hooks module.

Audits Win32 hook safety, concurrency & thread synchronization,
API error handling (DPI awareness, SetConsoleCtrlHandler return codes,
GetCursorPos bounds), and input processing edge cases.
"""

from __future__ import annotations

import ctypes
import inspect
import logging
import time
from typing import Any
from unittest.mock import MagicMock, patch

import input_hooks
from input_hooks import (
    CTRL_BREAK_EVENT,
    CTRL_C_EVENT,
    CTRL_CLOSE_EVENT,
    CTRL_LOGOFF_EVENT,
    CTRL_SHUTDOWN_EVENT,
    DEFAULT_PASSTHROUGH_KEYS,
    KBDLLHOOKSTRUCT,
    LLKHF_ALTDOWN,
    LLKHF_INJECTED,
    LLKHF_LOWER_IL_INJECTED,
    LLMHF_LOWER_IL_INJECTED,
    MSLLHOOKSTRUCT,
    RAWINPUT,
    RAWINPUTDEVICE,
    RAWINPUTHEADER,
    RAWMOUSE,
    VK_BACK,
    VK_ESCAPE,
    VK_F6,
    VK_F7,
    VK_F8,
    VK_F9,
    VK_F10,
    VK_F11,
    VK_LWIN,
    VK_OEM_3,
    VK_OEM_7,
    VK_OEM_COMMA,
    VK_OEM_MINUS,
    VK_OEM_PERIOD,
    VK_RETURN,
    VK_RWIN,
    VK_SPACE,
    VK_TAB,
    WM_KEYDOWN,
    WM_KEYUP,
    WM_LBUTTONDBLCLK,
    WM_LBUTTONUP,
    WM_MBUTTONDBLCLK,
    WM_MBUTTONUP,
    WM_MOUSEMOVE,
    WM_MOUSEWHEEL,
    WM_RBUTTONDBLCLK,
    WM_RBUTTONUP,
    WM_XBUTTONDBLCLK,
    WM_XBUTTONDOWN,
    WM_XBUTTONUP,
    XBUTTON1,
    XBUTTON2,
    InputHooks,
)


class TestWin32HookSafety:
    """Validate 32/64-bit alignment, field offsets, and callback lifetimes."""

    def test_kbdllhookstruct_layout_and_alignment(self) -> None:
        is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
        expected_size = 24 if is_64bit else 20
        assert ctypes.sizeof(KBDLLHOOKSTRUCT) == expected_size
        assert KBDLLHOOKSTRUCT.vkCode.offset == 0
        assert KBDLLHOOKSTRUCT.scanCode.offset == 4
        assert KBDLLHOOKSTRUCT.flags.offset == 8
        assert KBDLLHOOKSTRUCT.time.offset == 12
        assert KBDLLHOOKSTRUCT.dwExtraInfo.offset == 16

    def test_msllhookstruct_layout_and_alignment(self) -> None:
        is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
        expected_size = 32 if is_64bit else 24
        expected_extra_offset = 24 if is_64bit else 20
        assert ctypes.sizeof(MSLLHOOKSTRUCT) == expected_size
        assert MSLLHOOKSTRUCT.pt.offset == 0
        assert MSLLHOOKSTRUCT.mouseData.offset == 8
        assert MSLLHOOKSTRUCT.flags.offset == 12
        assert MSLLHOOKSTRUCT.time.offset == 16
        assert MSLLHOOKSTRUCT.dwExtraInfo.offset == expected_extra_offset

    def test_callback_wrapper_lifetime(self) -> None:
        hooks = InputHooks()
        assert hooks._kb_proc_ref is not None
        assert hooks._mouse_proc_ref is not None
        assert callable(hooks._kb_proc_ref)
        assert callable(hooks._mouse_proc_ref)


class TestConcurrencyAndAtomicState:
    """Validate thread synchronization, atomic state resets, and reentrancy."""

    def test_f8_atomic_state_activation(self) -> None:
        toggled_states: list[bool] = []
        hooks = InputHooks(on_toggle=lambda st: toggled_states.append(st), allow_any_window=True)

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F8
        kbd.flags = 0

        with (
            patch.object(input_hooks._user32, "SetCursorPos", return_value=True),
            patch.object(input_hooks._user32, "GetCursorPos", return_value=False),
            patch.object(input_hooks._user32, "GetSystemMetrics", return_value=1920),
        ):
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res != 1  # F8 toggle is never swallowed
            assert hooks._f8_held is True
            # O(1) callback: activation is queued, not synchronous
            assert hooks.active is False
            hooks.process_pending_actions()

        assert hooks.active is True
        assert toggled_states == [True]

        # Release F8 key
        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
        assert hooks._f8_held is False
        assert hooks.active is True

    def test_f8_atomic_state_deactivation(self) -> None:
        hooks = InputHooks()
        hooks._active = True
        hooks._keys_down.add(0x41)  # 'A'
        hooks._lbutton = True
        hooks._last_pt = (500, 500)

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F8
        kbd.flags = 0

        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        hooks.process_pending_actions()
        assert hooks.active is False
        assert len(hooks.get_keys_pressed()) == 0
        assert hooks._last_pt is None
        assert hooks.get_mouse_buttons() == (False, False, False, False, False)

    def test_f9_profile_cycle_atomic(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F9
        kbd.flags = 0

        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert res == 1  # Swallowed while active
        assert hooks._f9_held is True
        assert hooks.consume_profile_cycle() is True
        # Consumption resets the flag atomically
        assert hooks.consume_profile_cycle() is False

        # Release F9 key
        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
        assert hooks._f9_held is False

    def test_f10_stick_swap_atomic(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F10
        kbd.flags = 0

        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert res == 1  # Swallowed while active
        assert hooks._f10_held is True
        assert hooks.consume_stick_swap() is True
        # Consumption resets the flag atomically
        assert hooks.consume_stick_swap() is False

        # Release F10 key
        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
        assert hooks._f10_held is False

    def test_f10_passthrough_when_inactive(self) -> None:
        hooks = InputHooks()
        hooks._active = False

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F10
        kbd.flags = 0

        with patch("input_hooks._user32.CallNextHookEx", return_value=42):
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 42  # Passed through when inactive
            assert hooks._f10_held is True
            assert hooks.consume_stick_swap() is True
            assert hooks.consume_stick_swap() is False

        with patch("input_hooks._user32.CallNextHookEx", return_value=42):
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
            assert hooks._f10_held is False

    def test_f10_injected_ignored(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F10
        kbd.flags = LLKHF_INJECTED

        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert res == 1  # Swallowed while active
        assert hooks._f10_held is False
        assert hooks.consume_stick_swap() is False

    def test_f10_debounce_key_repeat(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F10
        kbd.flags = 0

        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert hooks.consume_stick_swap() is True

        # Second keydown while held does NOT request another swap
        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert hooks.consume_stick_swap() is False

        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
        assert hooks._f10_held is False

        # Keydown after release requests swap again
        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert hooks.consume_stick_swap() is True

    def test_f7_wake_pulse_atomic(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F7
        kbd.flags = 0

        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert res == 1  # Swallowed while active
        assert hooks._f7_held is True
        assert hooks.consume_wake_pulse() is True
        # Consumption resets the flag atomically
        assert hooks.consume_wake_pulse() is False

        # Release F7 key
        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
        assert hooks._f7_held is False

    def test_f7_passthrough_when_inactive(self) -> None:
        hooks = InputHooks()
        hooks._active = False

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F7
        kbd.flags = 0

        with patch("input_hooks._user32.CallNextHookEx", return_value=42):
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 42  # Passed through when inactive
            assert hooks._f7_held is True
            assert hooks.consume_wake_pulse() is True
            assert hooks.consume_wake_pulse() is False

        with patch("input_hooks._user32.CallNextHookEx", return_value=42):
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
            assert hooks._f7_held is False

    def test_f7_injected_ignored(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F7
        kbd.flags = LLKHF_INJECTED

        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert res == 1  # Swallowed while active
        assert hooks._f7_held is False
        assert hooks.consume_wake_pulse() is False

    def test_f7_debounce_key_repeat(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F7
        kbd.flags = 0

        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert hooks.consume_wake_pulse() is True

        # Second keydown while held does NOT request another pulse
        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert hooks.consume_wake_pulse() is False

        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
        assert hooks._f7_held is False

        # Keydown after release requests pulse again
        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert hooks.consume_wake_pulse() is True

    def test_reentrancy_in_stop_and_force_unhook(self) -> None:
        hooks = InputHooks()
        # Verify multiple calls to stop and force_unhook do not throw or deadlock
        hooks.stop()
        hooks.stop()
        hooks._force_unhook()
        hooks._force_unhook()
        assert not hooks.active

    def test_force_unhook_verifies_success_and_error_1404(self) -> None:
        """_force_unhook zeroes hook handles only when UnhookWindowsHookEx succeeds or returns 1404."""
        hooks = InputHooks()
        hooks._kb_hook = 0xAAAA
        hooks._mouse_hook = 0xBBBB

        # Unhook fails with error code other than 1404 (e.g. 5: Access Denied) -> handles not zeroed
        with (
            patch.object(input_hooks._user32, "UnhookWindowsHookEx", return_value=0),
            patch.object(input_hooks._kernel32, "GetLastError", return_value=5),
        ):
            hooks._force_unhook()
            assert hooks._kb_hook == 0xAAAA
            assert hooks._mouse_hook == 0xBBBB

        # Unhook returns 0 but GetLastError is 1404 (ERROR_INVALID_HOOK_HANDLE) -> handles zeroed
        with (
            patch.object(input_hooks._user32, "UnhookWindowsHookEx", return_value=0),
            patch.object(input_hooks._kernel32, "GetLastError", return_value=1404),
        ):
            hooks._force_unhook()
            assert hooks._kb_hook == 0
            assert hooks._mouse_hook == 0

        # Normal successful unhook (returns 1)
        hooks._kb_hook = 0x1111
        hooks._mouse_hook = 0x2222
        with patch.object(input_hooks._user32, "UnhookWindowsHookEx", return_value=1):
            hooks._force_unhook()
            assert hooks._kb_hook == 0
            assert hooks._mouse_hook == 0

    def test_f8_activation_exception_rolls_back_cleanly(self) -> None:
        """Exception during F8 cursor initialization rolls back active state cleanly (SIL-04)."""
        toggled: list[bool] = []
        hooks = InputHooks(on_toggle=lambda st: toggled.append(st), allow_any_window=True)
        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F8

        with patch.object(
            input_hooks._user32, "GetSystemMetrics", side_effect=RuntimeError("System error")
        ):
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            hooks.process_pending_actions()

        assert hooks.active is False
        assert hooks._center_pt is None
        assert hooks._last_pt is None
        assert toggled == [False]


class TestWin32APIErrorHandlingAndBounds:
    """Validate DPI awareness, SetConsoleCtrlHandler return codes, and GetCursorPos bounds."""

    def test_dpi_awareness_access_denied_handled(self) -> None:
        # If SetProcessDpiAwarenessContext returns False and GetLastError is 5 (Access Denied),
        # it means DPI awareness is already set, so it should return cleanly without raising.
        with (
            patch.object(input_hooks._user32, "SetProcessDpiAwarenessContext", return_value=0),
            patch.object(input_hooks._kernel32, "GetLastError", return_value=5),
        ):
            input_hooks._enable_per_monitor_dpi_awareness()

    def test_dpi_awareness_shcore_and_user32_fallbacks(self) -> None:
        """Verify fallback from SetProcessDpiAwarenessContext to shcore and user32."""
        with (
            patch.object(
                input_hooks._user32, "SetProcessDpiAwarenessContext", side_effect=AttributeError
            ),
            patch.object(ctypes, "WinDLL") as mock_windll,
        ):
            mock_shcore = MagicMock()
            mock_shcore.SetProcessDpiAwareness.return_value = 0
            mock_windll.return_value = mock_shcore
            input_hooks._enable_per_monitor_dpi_awareness()
            mock_shcore.SetProcessDpiAwareness.assert_called_once_with(2)

        with (
            patch.object(
                input_hooks._user32, "SetProcessDpiAwarenessContext", side_effect=AttributeError
            ),
            patch.object(ctypes, "WinDLL", side_effect=OSError("Not found")),
            patch.object(
                input_hooks._user32, "SetProcessDPIAware", return_value=1
            ) as mock_user32_dpi,
        ):
            input_hooks._enable_per_monitor_dpi_awareness()
            mock_user32_dpi.assert_called_once()

    def test_console_ctrl_handler_return_codes(self) -> None:
        hooks = InputHooks()
        # All console ctrl events must return 0 (FALSE) so downstream handlers (e.g. AppLifecycle) receive them
        assert hooks._console_ctrl_handler(CTRL_CLOSE_EVENT) == 0
        assert hooks._console_ctrl_handler(CTRL_LOGOFF_EVENT) == 0
        assert hooks._console_ctrl_handler(CTRL_SHUTDOWN_EVENT) == 0

        # Ctrl+C and Ctrl+Break must return 0 (FALSE) to allow Python SIGINT handler
        assert hooks._console_ctrl_handler(CTRL_C_EVENT) == 0
        assert hooks._console_ctrl_handler(CTRL_BREAK_EVENT) == 0

    def test_getcursorpos_bounds_validation(self) -> None:
        hooks = InputHooks(allow_any_window=True)
        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F8
        kbd.flags = 0

        def fake_get_system_metrics(n: int) -> int:
            if n in (0, 78):
                return 1920
            if n in (1, 79):
                return 1080
            return 0  # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 0

        # Case 1: Landed coordinates inside bounds
        def fake_get_cursor_pos_in_bounds(arg: Any) -> int:
            obj = getattr(arg, "_obj", getattr(arg, "contents", None))
            if obj is not None:
                obj.x = 960
                obj.y = 540
            return 1

        with (
            patch.object(
                input_hooks._user32, "GetSystemMetrics", side_effect=fake_get_system_metrics
            ),
            patch.object(input_hooks._user32, "SetCursorPos", return_value=True),
            patch.object(
                input_hooks._user32, "GetCursorPos", side_effect=fake_get_cursor_pos_in_bounds
            ),
        ):
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            hooks.process_pending_actions()
            assert hooks._last_pt == (960, 540)

        # Release F8 key
        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))

        # Deactivate
        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        hooks.process_pending_actions()
        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))

        # Case 2: Landed coordinates outside bounds (e.g. 5000, 5000)
        def fake_get_cursor_pos_out_of_bounds(arg: Any) -> int:
            obj = getattr(arg, "_obj", getattr(arg, "contents", None))
            if obj is not None:
                obj.x = 5000
                obj.y = 5000
            return 1

        with (
            patch.object(
                input_hooks._user32, "GetSystemMetrics", side_effect=fake_get_system_metrics
            ),
            patch.object(input_hooks._user32, "SetCursorPos", return_value=True),
            patch.object(
                input_hooks._user32, "GetCursorPos", side_effect=fake_get_cursor_pos_out_of_bounds
            ),
        ):
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            hooks.process_pending_actions()
            # Must fall back to screen center (960, 540)
            assert hooks._last_pt == (960, 540)


class TestEdgeCasesMessageProcessing:
    """Validate wheel deltas, XBUTTON bitwise logic, sanitization, and injection masking."""

    def test_mouse_wheel_signed_delta_extraction(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0

        # Positive delta (+120)
        ms.mouseData = 120 << 16
        res = hooks._mouse_ll_proc(0, WM_MOUSEWHEEL, ctypes.addressof(ms))
        assert res == 1
        assert hooks.consume_wheel_delta() == 120

        # Negative delta (-120: 0xFF88 in high word)
        ms.mouseData = 0xFF880000
        res = hooks._mouse_ll_proc(0, WM_MOUSEWHEEL, ctypes.addressof(ms))
        assert res == 1
        assert hooks.consume_wheel_delta() == -120

    def test_mouse_horizontal_wheel_extraction(self) -> None:
        """Horizontal wheel scroll delta (WM_MOUSEHWHEEL) is ignored per UI-08."""
        hooks = InputHooks()
        hooks._active = True

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0

        # Positive horizontal delta (+120) is swallowed without accumulation
        ms.mouseData = 120 << 16
        res = hooks._mouse_ll_proc(0, input_hooks.WM_MOUSEHWHEEL, ctypes.addressof(ms))
        assert res == 1
        assert hooks.consume_wheel_delta() == 0

    def test_custom_passthrough_keys_configuration(self) -> None:
        """Constructor properly accepts and applies custom passthrough keys."""
        hooks = InputHooks(passthrough_keys=[0x41, 0x42])
        assert 0x41 in hooks._passthrough_keys
        assert 0x42 in hooks._passthrough_keys
        assert input_hooks.VK_LWIN not in hooks._passthrough_keys

    def test_xbutton_bitwise_processing(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0

        # XBUTTON1 down
        ms.mouseData = XBUTTON1 << 16
        hooks._mouse_ll_proc(0, WM_XBUTTONDOWN, ctypes.addressof(ms))
        assert hooks.get_extra_mouse_buttons() == (True, False)

        # XBUTTON2 down (both active)
        ms.mouseData = (XBUTTON1 | XBUTTON2) << 16
        hooks._mouse_ll_proc(0, WM_XBUTTONDOWN, ctypes.addressof(ms))
        assert hooks.get_extra_mouse_buttons() == (True, True)

        # XBUTTON1 up
        ms.mouseData = XBUTTON1 << 16
        hooks._mouse_ll_proc(0, WM_XBUTTONUP, ctypes.addressof(ms))
        assert hooks.get_extra_mouse_buttons() == (False, True)

        # XBUTTON2 up
        ms.mouseData = XBUTTON2 << 16
        hooks._mouse_ll_proc(0, WM_XBUTTONUP, ctypes.addressof(ms))
        assert hooks.get_extra_mouse_buttons() == (False, False)

    def test_double_click_mapping(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0

        # Left double-click should set lbutton True
        hooks._mouse_ll_proc(0, WM_LBUTTONDBLCLK, ctypes.addressof(ms))
        assert hooks._lbutton is True
        hooks._mouse_ll_proc(0, WM_LBUTTONUP, ctypes.addressof(ms))
        assert hooks._lbutton is False

        # Right double-click
        hooks._mouse_ll_proc(0, WM_RBUTTONDBLCLK, ctypes.addressof(ms))
        assert hooks._rbutton is True
        hooks._mouse_ll_proc(0, WM_RBUTTONUP, ctypes.addressof(ms))
        assert hooks._rbutton is False

        # Middle double-click
        hooks._mouse_ll_proc(0, WM_MBUTTONDBLCLK, ctypes.addressof(ms))
        assert hooks._mbutton is True
        hooks._mouse_ll_proc(0, WM_MBUTTONUP, ctypes.addressof(ms))
        assert hooks._mbutton is False

        # XBUTTON double-click
        ms.mouseData = XBUTTON1 << 16
        hooks._mouse_ll_proc(0, WM_XBUTTONDBLCLK, ctypes.addressof(ms))
        assert hooks._xbutton1 is True
        hooks._mouse_ll_proc(0, WM_XBUTTONUP, ctypes.addressof(ms))
        assert hooks._xbutton1 is False

    def test_virtual_key_code_sanitization(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.flags = 0

        with patch.object(input_hooks._user32, "CallNextHookEx", return_value=0) as mock_call_next:
            # vkCode = 0 (invalid)
            kbd.vkCode = 0
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            mock_call_next.assert_called()
            assert len(hooks.get_keys_pressed()) == 0

            # vkCode > 255 (invalid)
            mock_call_next.reset_mock()
            kbd.vkCode = 0x1234
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            mock_call_next.assert_called()
            assert len(hooks.get_keys_pressed()) == 0

            # Valid key (0x41 = 'A')
            kbd.vkCode = 0x41
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 1  # Swallowed
            assert 0x41 in hooks.get_keys_pressed()

    def test_injection_flag_masking(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F8

        # Standard injection
        kbd.flags = LLKHF_INJECTED
        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert hooks._f8_held is False
        assert hooks.active is True  # Did not toggle

        # Lower-IL injection
        kbd.flags = LLKHF_LOWER_IL_INJECTED
        hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert hooks._f8_held is False
        assert hooks.active is True

        # Mouse lower-IL injection
        ms = MSLLHOOKSTRUCT()
        ms.flags = LLMHF_LOWER_IL_INJECTED
        ms.pt.x = 200
        ms.pt.y = 200
        hooks._last_pt = (100, 100)
        res = hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms))
        assert res == 1
        dx, dy = hooks.consume_mouse_delta()
        assert dx == 0
        assert dy == 0


class TestMouseTrackingAndRecentering:
    """Validate mouse delta tracking, baseline progression, and cursor recentering."""

    def test_mouse_movement_relative_delta_progression(self) -> None:
        """WM_MOUSEMOVE is swallowed O(1) by WH_MOUSE_LL (UI-04) while Raw Input records deltas."""
        hooks = InputHooks()
        hooks._active = True
        hooks._raw_input_registered = True
        hooks._last_raw_input_time = time.monotonic()
        hooks._center_pt = (100, 100)
        hooks._last_pt = (100, 100)

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0

        # Step 1: WH_MOUSE_LL swallows pointer movement without drift when Raw Input is active
        ms.pt.x = 110
        ms.pt.y = 100
        res = hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms))
        assert res == 1
        dx, dy = hooks.consume_mouse_delta()
        assert dx == 0
        assert dy == 0

        # Step 2: Raw Input accumulates hardware deltas
        hooks._record_raw_mouse_delta(10, 0)
        dx1, dy1 = hooks.consume_mouse_delta()
        assert dx1 == 10
        assert dy1 == 0

        hooks._record_raw_mouse_delta(15, -5)
        dx2, dy2 = hooks.consume_mouse_delta()
        assert dx2 == 15
        assert dy2 == -5

    def test_cursor_recentering_when_threshold_exceeded(self) -> None:
        """WH_MOUSE_LL swallows pointer movement in O(1) time without blocking calls (UI-03)."""
        hooks = InputHooks()
        hooks._active = True
        hooks._raw_input_registered = True
        hooks._last_raw_input_time = time.monotonic()
        hooks._center_pt = (960, 540)
        hooks._last_pt = (960, 540)
        hooks._recenter_threshold = 150

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0

        with patch.object(input_hooks._user32, "SetCursorPos") as mock_set_cursor:
            # Move relative to center: return 1 swallows movement without SetCursorPos in hook callback
            ms.pt.x = 1010
            ms.pt.y = 540
            res = hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms))
            assert res == 1
            mock_set_cursor.assert_not_called()
            assert hooks._last_pt == (960, 540)
            dx1, dy1 = hooks.consume_mouse_delta()
            assert dx1 == 0
            assert dy1 == 0

    def test_stop_unclips_cursor(self) -> None:
        hooks = InputHooks()
        with patch.object(input_hooks._user32, "ClipCursor") as mock_clip:
            hooks.stop()
            mock_clip.assert_called_with(None)

    def test_concurrent_f8_toggle_and_mouse_move(self) -> None:
        """Stress test rapid F8 toggles (50 Hz) concurrent with continuous mouse moves."""
        import threading
        import time

        hooks = InputHooks()
        kbd_down = KBDLLHOOKSTRUCT(vkCode=VK_F8, flags=0)
        kbd_up = KBDLLHOOKSTRUCT(vkCode=VK_F8, flags=0)
        errors: list[str] = []

        def toggle_worker() -> None:
            for _ in range(100):
                hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_down))
                hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_up))
                time.sleep(0.001)

        def mouse_worker() -> None:
            ms = MSLLHOOKSTRUCT()
            for i in range(500):
                ms.pt.x = i % 300
                ms.pt.y = i % 300
                hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms))
                if not hooks.active and hooks._last_pt is not None:
                    errors.append(f"Stale _last_pt while inactive: {hooks._last_pt}")

        t1 = threading.Thread(target=toggle_worker)
        t2 = threading.Thread(target=mouse_worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert errors == [], f"Detected race conditions: {errors[:5]}"

    def test_hook_is_healthy_property(self) -> None:
        hooks = InputHooks()
        assert hooks.is_healthy is False
        hooks._running = True
        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = True
        hooks._thread = mock_thread
        hooks._kb_hook = 101
        hooks._mouse_hook = 202
        assert hooks.is_healthy is True

        # If thread dies
        mock_thread.is_alive.return_value = False
        assert hooks.is_healthy is False

        # If unhooked
        mock_thread.is_alive.return_value = True
        hooks._kb_hook = 0
        assert hooks.is_healthy is False

    def test_setcursorpos_failure_does_not_corrupt_last_pt(self) -> None:
        hooks = InputHooks()
        hooks._active = True
        hooks._center_pt = (960, 540)
        hooks._last_pt = (960, 540)
        hooks._recenter_threshold = 150

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0
        ms.pt.x = 1200
        ms.pt.y = 540

        # _last_pt remains anchored at _center_pt (960, 540)
        with patch.object(input_hooks._user32, "SetCursorPos", return_value=0):
            res = hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms))
            assert res == 1
            assert hooks._last_pt == (960, 540)

    def test_multi_monitor_screen_center_detection(self) -> None:
        def fake_metrics(n: int) -> int:
            if n == 0:  # SM_CXSCREEN
                return 1920
            if n == 1:  # SM_CYSCREEN
                return 1080
            if n == 76:  # SM_XVIRTUALSCREEN
                return 0
            if n == 77:  # SM_YVIRTUALSCREEN
                return 0
            if n == 78:  # SM_CXVIRTUALSCREEN (dual 1080p monitors)
                return 3840
            if n == 79:  # SM_CYVIRTUALSCREEN
                return 1080
            return 0

        # Cursor is on monitor 2 at x=2500, y=500
        # Monitor 2 is from 1920 to 3840, center is (2880, 540)
        def fake_get_monitor_info(h: Any, p_mi: Any) -> int:
            mi = getattr(p_mi, "_obj", getattr(p_mi, "contents", None))
            if mi is not None:
                mi.rcMonitor.left = 1920
                mi.rcMonitor.top = 0
                mi.rcMonitor.right = 3840
                mi.rcMonitor.bottom = 1080
            return 1

        with (
            patch.object(input_hooks._user32, "GetSystemMetrics", side_effect=fake_metrics),
            patch.object(input_hooks._user32, "MonitorFromPoint", return_value=12345),
            patch.object(input_hooks._user32, "GetMonitorInfoW", side_effect=fake_get_monitor_info),
        ):
            cx, cy, rc = input_hooks._get_screen_center((2500, 500))
            assert cx == 2880
            assert cy == 540
            assert rc is not None
            assert rc.left == 1920 and rc.right == 3840


class TestWindowSwitchAndPreCaptureKeys:
    """Validate Alt+Tab / Win auto-deactivation, F11 passthrough, and pre-capture held key release."""

    def test_alt_tab_auto_deactivation_and_passthrough(self) -> None:
        toggled_states: list[bool] = []

        def _on_toggle(st: bool) -> None:
            toggled_states.append(st)

        hooks = InputHooks(on_toggle=_on_toggle)
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_TAB
        kbd.flags = LLKHF_ALTDOWN

        with patch.object(input_hooks._user32, "CallNextHookEx", return_value=42) as mock_next:
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 42
            mock_next.assert_called_once()

        assert hooks.active is False
        hooks.process_pending_actions()
        assert toggled_states == [False]

    def test_windows_key_auto_deactivation(self) -> None:
        toggled_states: list[bool] = []

        def _on_toggle(st: bool) -> None:
            toggled_states.append(st)

        for win_vk in (VK_LWIN, VK_RWIN):
            toggled_states.clear()
            hooks = InputHooks(on_toggle=_on_toggle)
            hooks._active = True

            kbd = KBDLLHOOKSTRUCT()
            kbd.vkCode = win_vk
            kbd.flags = 0

            with patch.object(input_hooks._user32, "CallNextHookEx", return_value=42) as mock_next:
                res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
                assert res == 42
                mock_next.assert_called_once()

            assert hooks.active is False
            hooks.process_pending_actions()
            assert toggled_states == [False]

    def test_pre_capture_held_key_release_passthrough(self) -> None:
        hooks = InputHooks()
        hooks._active = True
        # W key (0x57) was pressed BEFORE F8 capture, so it is NOT in _keys_down
        assert 0x57 not in hooks._keys_down

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = 0x57
        kbd.flags = 0

        # When released (WM_KEYUP), must pass through so browser releases the key
        with patch.object(input_hooks._user32, "CallNextHookEx", return_value=42) as mock_next:
            res = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
            assert res == 42
            mock_next.assert_called_once()

    def test_in_capture_key_release_swallowed(self) -> None:
        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = 0x57  # 'W'
        kbd.flags = 0

        # Press down during capture -> recorded and swallowed
        res_down = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        assert res_down == 1
        assert 0x57 in hooks.get_keys_pressed()

        # Release during capture -> discarded and swallowed
        with patch.object(input_hooks._user32, "CallNextHookEx") as mock_next:
            res_up = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
            assert res_up == 1
            mock_next.assert_not_called()
        assert 0x57 not in hooks.get_keys_pressed()

    def test_f11_fullscreen_passthrough(self) -> None:
        assert VK_F11 in DEFAULT_PASSTHROUGH_KEYS

        hooks = InputHooks()
        hooks._active = True

        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = VK_F11
        kbd.flags = 0

        with patch.object(input_hooks._user32, "CallNextHookEx", return_value=42) as mock_next:
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 42
            mock_next.assert_called_once()

        # Capture remains active when F11 passes through
        assert hooks.active is True

    def test_reset_held_inputs(self) -> None:
        hooks = InputHooks()
        hooks._dx = 55
        hooks._dy = -33
        hooks._wheel_delta = 120
        hooks._lbutton = True
        hooks._rbutton = True
        hooks._mbutton = True
        hooks._xbutton1 = True
        hooks._xbutton2 = True

        hooks.reset_held_inputs()

        assert hooks._dx == 0
        assert hooks._dy == 0
        assert hooks._wheel_delta == 0
        assert hooks._lbutton is False
        assert hooks._rbutton is False
        assert hooks._mbutton is False
        assert hooks._xbutton1 is False
        assert hooks._xbutton2 is False

    def test_foreground_window_check_and_deactivate(self) -> None:
        toggled: list[bool] = []

        def _on_toggle(st: bool) -> None:
            toggled.append(st)

        hooks = InputHooks(on_toggle=_on_toggle, allow_any_window=True)

        # Inactive or target_hwnd == 0 always returns True
        assert hooks.check_foreground_window() is True

        hooks._active = True
        hooks._target_hwnd = 0x1234

        # Foreground matches target -> returns True, remains active
        with patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x1234):
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert len(toggled) == 0

        # Foreground changed to 0x5678 -> returns False, auto-deactivates, fires on_toggle(False)
        with patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x5678):
            assert hooks.check_foreground_window() is False
            assert hooks.active is False
            assert hooks._target_hwnd == 0
            assert toggled == [False]

    def test_f8_activation_records_target_hwnd(self) -> None:
        hooks = InputHooks(allow_any_window=True)
        kbd = KBDLLHOOKSTRUCT()
        kbd.vkCode = input_hooks.VK_F8
        kbd.flags = 0

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0xABCD),
            patch.object(input_hooks._user32, "SetCursorPos"),
            patch.object(input_hooks._user32, "ClipCursor"),
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=0),
        ):
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            hooks.process_pending_actions()
            assert hooks.active is True
            assert hooks._target_hwnd == 0xABCD

    def test_foreground_window_chromium_fullscreen_pid_match(self) -> None:
        """When Chromium toggles F11 fullscreen, matching process ID preserves capture and updates target HWND."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 0x1000
        hooks._target_pid = 7777

        def fake_pid(h: Any, ptr: Any) -> int:
            ptr._obj.value = 7777
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x3000),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId", side_effect=fake_pid),
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
        ):
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert hooks._target_hwnd == 0x3000

    def test_foreground_window_different_process_auto_deactivates(self) -> None:
        """Focusing an unrelated window belonging to a different process causes auto-deactivation."""
        toggled: list[bool] = []
        hooks = InputHooks(on_toggle=lambda st: toggled.append(st))
        hooks._active = True
        hooks._target_hwnd = 0x1000
        hooks._target_pid = 7777

        def diff_pid(h: Any, ptr: Any) -> int:
            ptr._obj.value = 8888
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x4000),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId", side_effect=diff_pid),
        ):
            assert hooks.check_foreground_window() is False
            assert hooks.active is False
            assert hooks._target_hwnd == 0
            assert hooks._target_pid == 0
            assert toggled == [False]

    def test_foreground_window_null_hwnd_auto_deactivates(self) -> None:
        """Focus lost to null/desktop auto-deactivates after 3 consecutive checks."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 0x1000

        with patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0):
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert hooks.check_foreground_window() is False
            assert hooks.active is False

    def test_foreground_window_chromium_fullscreen_lazy_pid_resolution(self) -> None:
        """When _target_pid is 0, check_foreground_window lazily queries and caches target PID."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 0x1000
        assert hooks._target_pid == 0

        def fake_pid(h: Any, ptr: Any) -> int:
            ptr._obj.value = 5555
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x2500),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId", side_effect=fake_pid),
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
        ):
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert hooks._target_pid == 5555
            assert hooks._target_hwnd == 0x2500

    def test_foreground_window_exception_auto_deactivates(self) -> None:
        """If GetForegroundWindow raises an exception, foreground check safely auto-deactivates."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 0x1000
        hooks._target_pid = 7777

        with patch.object(
            input_hooks._user32, "GetForegroundWindow", side_effect=OSError("Win32 error")
        ):
            assert hooks.check_foreground_window() is False
            assert hooks.active is False

    def test_foreground_window_initial_zero_target_binds_to_current(self) -> None:
        """If capture starts when foreground is 0 (desktop), it safely binds to foreground window."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 0
        hooks._target_pid = 0

        def fake_pid(h: Any, ptr: Any) -> int:
            ptr._obj.value = 4321
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x5000),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId", side_effect=fake_pid),
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
        ):
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert hooks._target_hwnd == 0x5000
            assert hooks._target_pid == 4321

    def test_check_foreground_window_aborts_if_deactivated_during_pid_query(self) -> None:
        """If capture becomes inactive while querying PID, check_foreground_window returns False without modifying target."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 0x1000
        hooks._target_pid = 7777

        def deactivate_during_call(h: Any, ptr: Any) -> int:
            hooks._active = False
            ptr._obj.value = 7777
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x3000),
            patch.object(
                input_hooks._user32, "GetWindowThreadProcessId", side_effect=deactivate_during_call
            ),
        ):
            assert hooks.check_foreground_window() is False
            assert hooks._target_hwnd == 0x1000

    def test_check_foreground_window_adopts_from_terminal_process_name(self) -> None:
        """If target process is a terminal image (e.g. windowsterminal.exe), switching to game/browser adopts it."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 0x1000
        hooks._target_pid = 8888  # WindowsTerminal.exe

        def fake_pid(h: Any, ptr: Any) -> int:
            ptr._obj.value = 9999  # chrome.exe
            return 1

        def fake_proc_name(pid: int) -> str:
            if pid == 8888:
                return "windowsterminal.exe"
            if pid == 9999:
                return "chrome.exe"
            return ""

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x2000),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId", side_effect=fake_pid),
            patch("input_hooks.get_process_image_name", side_effect=fake_proc_name),
        ):
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert hooks._target_hwnd == 0x2000
            assert hooks._target_pid == 9999

    def test_check_foreground_window_adopts_within_same_application(self) -> None:
        """Switching between tabs or windows of the same application adopts the new HWND/PID."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 0x1000
        hooks._target_pid = 5001  # Chrome tab 1

        def fake_pid(h: Any, ptr: Any) -> int:
            ptr._obj.value = 5002  # Chrome tab 2 (different PID)
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x2000),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId", side_effect=fake_pid),
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
        ):
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert hooks._target_hwnd == 0x2000
            assert hooks._target_pid == 5002

    def test_momentary_ui_clutch_activation_and_release(self) -> None:
        """Holding ~ (VK_OEM_3) temporarily unswallows events and unclips cursor; releasing restores capture."""
        hooks = InputHooks()
        hooks._active = True
        hooks._center_pt = (960, 540)
        hooks._last_pt = (960, 540)

        # Pre-seed held inputs to verify they get cleared when clutch is engaged
        hooks._keys_down.add(65)
        hooks._lbutton = True
        hooks._rbutton = True
        hooks._mbutton = True
        hooks._xbutton1 = True
        hooks._xbutton2 = True
        hooks._dx = 15
        hooks._dy = -20
        hooks._wheel_delta = 120

        kbd_down = KBDLLHOOKSTRUCT()
        kbd_down.vkCode = VK_OEM_3
        kbd_down.flags = 0

        with (
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=42),
            patch.object(input_hooks._user32, "ClipCursor") as mock_clip,
            patch.object(input_hooks._user32, "SetCursorPos") as mock_set_cursor,
        ):
            # 1. Keydown on ~: swallowed (return 1), activates clutch, clears held inputs, queues unclip
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_down))
            assert res == 1
            assert hooks.clutch_active is True
            hooks.process_pending_actions()
            mock_clip.assert_called_with(None)
            assert len(hooks._keys_down) == 0
            assert hooks._lbutton is False
            assert hooks._rbutton is False
            assert hooks._mbutton is False
            assert hooks._xbutton1 is False
            assert hooks._xbutton2 is False
            assert hooks._dx == 0
            assert hooks._dy == 0
            assert hooks._wheel_delta == 0

            # 2. While clutch is active, mouse move passes through to Windows/Chrome
            ms = MSLLHOOKSTRUCT()
            ms.flags = 0
            ms.pt.x = 500
            ms.pt.y = 300
            res_m = hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms))
            assert res_m == 42

            # 3. Keyup on ~: swallowed (return 1), deactivates clutch, queues recenter to (960, 540)
            kbd_up = KBDLLHOOKSTRUCT()
            kbd_up.vkCode = VK_OEM_3
            kbd_up.flags = 0
            res_up = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_up))
            assert res_up == 1
            assert hooks.clutch_active is False
            hooks.process_pending_actions()
            mock_set_cursor.assert_called_with(960, 540)

            # 4. When inactive, VK_OEM_3 passes through to CallNextHookEx (42) and clutch does not engage
            hooks._active = False
            res_inact = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_down))
            assert res_inact == 42
            assert hooks.clutch_active is False
            res_inact_up = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_up))
            assert res_inact_up == 42
            assert hooks.clutch_active is False

    def test_alt_tab_while_clutch_active_deactivates_capture(self) -> None:
        """Pressing Alt+Tab while momentary clutch is held cleanly deactivates capture."""
        toggled_states: list[bool] = []
        hooks = InputHooks(on_toggle=lambda st: toggled_states.append(st))
        hooks._active = True
        hooks._center_pt = (960, 540)
        hooks._last_pt = (960, 540)

        kbd_clutch = KBDLLHOOKSTRUCT()
        kbd_clutch.vkCode = VK_OEM_3
        kbd_clutch.flags = 0

        with (
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=42),
            patch.object(input_hooks._user32, "ClipCursor"),
        ):
            # Engage clutch
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_clutch))
            assert hooks.clutch_active is True

            # Alt+Tab arrives
            kbd_alt_tab = KBDLLHOOKSTRUCT()
            kbd_alt_tab.vkCode = input_hooks.VK_TAB
            kbd_alt_tab.flags = input_hooks.LLKHF_ALTDOWN

            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_alt_tab))
            assert res == 42
            assert hooks.active is False
            assert hooks.clutch_active is False
            hooks.process_pending_actions()
            assert toggled_states == [False]


class TestTrack1HookLifecycleAndRawInput:
    """Test suite specifically verifying UI-01, UI-02, UI-03, UI-04, UI-08 fixes."""

    def test_ui01_activate_public_method(self) -> None:
        """UI-01: activate() sets center_pt, target_hwnd/pid, monitor_rc, and clips cursor."""
        toggled: list[bool] = []
        hooks = InputHooks(on_toggle=lambda st: toggled.append(st))

        def fake_metrics(n: int) -> int:
            if n in (0, 78):
                return 1920
            if n in (1, 79):
                return 1080
            return 0

        def fake_pid(hwnd: Any, pid_ref: Any) -> int:
            getattr(pid_ref, "_obj", pid_ref).value = 12345
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=12345),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId", side_effect=fake_pid),
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
            patch.object(input_hooks._user32, "GetSystemMetrics", side_effect=fake_metrics),
            patch.object(input_hooks._user32, "SetCursorPos", return_value=True) as mock_set_cursor,
            patch.object(input_hooks._user32, "ClipCursor", return_value=True) as mock_clip,
            patch.object(input_hooks._user32, "GetCursorPos", return_value=False),
        ):
            hooks.activate()

        assert hooks.active is True
        assert hooks._target_hwnd == 12345
        assert hooks._center_pt == (960, 540)
        assert hooks._last_pt == (960, 540)
        mock_set_cursor.assert_called_with(960, 540)
        mock_clip.assert_called_once()
        assert toggled == [True]

    def test_ui02_f7_swallowed_when_browser_in_foreground(self) -> None:
        """UI-02: F7 is swallowed (return 1) when browser is foreground even if capture is inactive."""
        hooks = InputHooks()
        hooks._active = False

        kbd = KBDLLHOOKSTRUCT(vkCode=VK_F7, flags=0)

        # 1. When Chrome is foreground: F7 must be swallowed (return 1)
        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=111),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId") as mock_pid,
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
        ):

            def set_pid(hwnd: Any, pid_ref: Any) -> int:
                pid_obj = getattr(pid_ref, "_obj", getattr(pid_ref, "contents", None))
                if pid_obj is not None:
                    pid_obj.value = 1111
                return 1

            mock_pid.side_effect = set_pid

            hooks.refresh_foreground_cache()
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 1  # Swallowed!
            assert hooks.consume_wake_pulse() is True
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))

        # 2. When Edge is foreground: F7 must be swallowed
        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=222),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId") as mock_pid,
            patch("input_hooks.get_process_image_name", return_value="msedge.exe"),
        ):
            mock_pid.side_effect = set_pid
            hooks.refresh_foreground_cache()
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 1
            assert hooks.consume_wake_pulse() is True
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))

        # 3. When Brave is foreground: F7 must be swallowed
        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=333),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId") as mock_pid,
            patch("input_hooks.get_process_image_name", return_value="brave.exe"),
        ):
            mock_pid.side_effect = set_pid
            hooks.refresh_foreground_cache()
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 1
            assert hooks.consume_wake_pulse() is True
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))

        # 4. When non-browser (e.g. notepad.exe) is foreground: F7 passes through
        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=444),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId") as mock_pid,
            patch("input_hooks.get_process_image_name", return_value="notepad.exe"),
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=42),
        ):
            mock_pid.side_effect = set_pid
            hooks.refresh_foreground_cache()
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 42  # Passed through!
            assert hooks.consume_wake_pulse() is True
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))

    def test_ui03_o1_callbacks_and_worker_dispatch(self) -> None:
        """UI-03: Heavy Win32 calls are offloaded to worker thread when alive."""
        hooks = InputHooks()
        executed: list[str] = []

        # When worker thread is alive
        mock_worker = MagicMock()
        mock_worker.is_alive.return_value = True
        hooks._worker_thread = mock_worker

        hooks._dispatch_win32_call(lambda: executed.append("win32_call"))
        assert executed == []  # Not executed synchronously!
        assert hooks._work_queue.qsize() == 1

        # Draining queue executes task
        task = hooks._work_queue.get_nowait()
        assert task is not None
        task()
        assert executed == ["win32_call"]

    def test_ui04_raw_input_delta_accumulation(self) -> None:
        """UI-04: Raw Input collects hardware deltas, suppressed when inactive or clutching."""
        hooks = InputHooks()

        # Inactive: deltas ignored
        hooks._record_raw_mouse_delta(10, 20)
        assert hooks.consume_mouse_delta() == (0, 0)

        # Active: deltas recorded
        hooks._active = True
        hooks._record_raw_mouse_delta(5, -8)
        hooks._record_raw_mouse_delta(12, 4)
        assert hooks.consume_mouse_delta() == (17, -4)
        assert hooks.consume_mouse_delta() == (0, 0)

        # Clutch active: deltas suppressed
        hooks._clutch_active = True
        hooks._record_raw_mouse_delta(30, 40)
        assert hooks.consume_mouse_delta() == (0, 0)

    def test_ui04_structure_layouts(self) -> None:
        """UI-04: RAWINPUT structs match Win32 ABI specifications."""
        is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
        expected_header_size = 24 if is_64bit else 16
        expected_rawinput_size = 48 if is_64bit else 40

        assert ctypes.sizeof(RAWINPUTDEVICE) == (16 if is_64bit else 12)
        assert ctypes.sizeof(RAWINPUTHEADER) == expected_header_size
        assert ctypes.sizeof(RAWMOUSE) == 24
        assert ctypes.sizeof(RAWINPUT) == expected_rawinput_size
        assert RAWMOUSE.lLastX.offset == 12
        assert RAWMOUSE.lLastY.offset == 16

    def test_ui08_clutch_release_focus_loss_auto_deactivates(self) -> None:
        """UI-08: Releasing clutch after clicking another window deactivates capture without re-clipping."""
        hooks = InputHooks()
        hooks._active = True
        hooks._target_hwnd = 1000
        hooks._target_pid = 2000
        hooks._center_pt = (960, 540)
        hooks._clutch_active = True
        hooks._clutch_held = True

        kbd_up = KBDLLHOOKSTRUCT(vkCode=VK_OEM_3, flags=0)

        def fake_proc_name(pid: int) -> str:
            if pid == 2000:
                return "chrome.exe"
            return "notepad.exe"

        # Foreground window shifted to an untargeted app (hwnd 5555, pid 6666, notepad.exe)
        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=5555),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId") as mock_pid,
            patch("input_hooks.get_process_image_name", side_effect=fake_proc_name),
            patch.object(input_hooks._user32, "SetCursorPos") as mock_set_cursor,
            patch.object(input_hooks._user32, "ClipCursor"),
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=42),
        ):

            def set_pid(hwnd: Any, pid_ref: Any) -> int:
                pid_obj = getattr(pid_ref, "_obj", getattr(pid_ref, "contents", None))
                if pid_obj is not None:
                    pid_obj.value = 6666
                return 1

            mock_pid.side_effect = set_pid

            hooks.refresh_foreground_cache()
            res = hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_up))
            hooks.process_pending_actions()
            assert res == 42  # Capture was deactivated, passed to next hook
            assert hooks.active is False  # Auto-deactivated!
            assert hooks.clutch_active is False
            mock_set_cursor.assert_not_called()  # Did NOT re-center onto wrong window!


class TestOskModeHooks:
    """Validate F6 OSK mode toggling, key queuing, and Escape dismissal."""

    def test_f6_toggle_when_active(self) -> None:
        hooks = InputHooks()
        hooks._active = True
        assert hooks.is_osk_mode() is False

        kbd_f6 = KBDLLHOOKSTRUCT(vkCode=VK_F6, flags=0)

        # First press: turns OSK mode ON and swallows (return 1)
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_f6))
        assert res == 1
        assert hooks.is_osk_mode() is True

        # Key up
        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_f6))
        assert hooks.is_osk_mode() is True

        # Add a test key to queue
        hooks._osk_queue.append("test")

        # Second press: turns OSK mode OFF, clears queue, swallows (return 1)
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_f6))
        assert res == 1
        assert hooks.is_osk_mode() is False
        assert hooks.consume_osk_keys() == []

    def test_f6_passthrough_when_inactive(self) -> None:
        hooks = InputHooks()
        hooks._active = False
        kbd_f6 = KBDLLHOOKSTRUCT(vkCode=VK_F6, flags=0)

        with patch("input_hooks._user32.CallNextHookEx", return_value=99):
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_f6))
            assert res == 99
            assert hooks.is_osk_mode() is False

    def test_osk_key_swallowing_and_queuing(self) -> None:
        hooks = InputHooks()
        hooks._active = True
        hooks.set_osk_mode(True)

        # Press 'A' -> 'a'
        kbd_a = KBDLLHOOKSTRUCT(vkCode=ord("A"), flags=0)
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_a))
        assert res == 1
        hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_a))

        # Press '1' -> '1'
        kbd_1 = KBDLLHOOKSTRUCT(vkCode=ord("1"), flags=0)
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_1))
        assert res == 1

        # Press Space -> ' '
        kbd_space = KBDLLHOOKSTRUCT(vkCode=VK_SPACE, flags=0)
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_space))
        assert res == 1

        # Press Backspace -> '\b'
        kbd_back = KBDLLHOOKSTRUCT(vkCode=VK_BACK, flags=0)
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_back))
        assert res == 1

        # Press Return -> '\r'
        kbd_ret = KBDLLHOOKSTRUCT(vkCode=VK_RETURN, flags=0)
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_ret))
        assert res == 1

        # Press OEM punctuation: comma, period, minus, single-quote
        for vk_code, _expected_char in [
            (VK_OEM_COMMA, ","),
            (VK_OEM_PERIOD, "."),
            (VK_OEM_MINUS, "-"),
            (VK_OEM_7, "'"),
        ]:
            kbd = KBDLLHOOKSTRUCT(vkCode=vk_code, flags=0)
            res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            assert res == 1

        consumed = hooks.consume_osk_keys()
        assert consumed == ["a", "1", " ", "\b", "\r", ",", ".", "-", "'"]
        assert hooks.consume_osk_keys() == []  # Atomic consumption

        # Crucial: Game controls set (_keys_down) must NOT have received any of these!
        assert len(hooks.get_keys_pressed()) == 0

    def test_escape_exits_osk_mode(self) -> None:
        hooks = InputHooks()
        hooks._active = True
        hooks.set_osk_mode(True)
        hooks._osk_queue.append("x")

        kbd_esc = KBDLLHOOKSTRUCT(vkCode=VK_ESCAPE, flags=0)
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_esc))
        assert res == 1
        assert hooks.is_osk_mode() is False
        assert hooks.consume_osk_keys() == []

    def test_deactivate_resets_osk_mode(self) -> None:
        hooks = InputHooks()
        hooks._active = True
        hooks.set_osk_mode(True)
        hooks._osk_queue.append("temp")

        hooks.deactivate()
        assert hooks.is_osk_mode() is False
        assert hooks.consume_osk_keys() == []

    def test_f6_entry_clears_held_keys_and_mouse_inputs(self) -> None:
        """Entering OSK mode via F6 clears held keyboard and mouse states so nothing sticks."""
        hooks = InputHooks()
        hooks._active = True
        hooks._keys_down.add(ord("W"))
        hooks._lbutton = True
        hooks._rbutton = True
        hooks._dx = 25
        hooks._dy = -15
        hooks._wheel_delta = 120

        kbd_f6 = KBDLLHOOKSTRUCT(vkCode=VK_F6, flags=0)
        prev_epoch = hooks.osk_epoch
        res = hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_f6))
        assert res == 1
        assert hooks.is_osk_mode() is True
        assert hooks.osk_epoch == prev_epoch + 1
        assert len(hooks.get_keys_pressed()) == 0
        assert hooks.get_mouse_buttons() == (False, False, False, False, False)
        assert hooks.consume_mouse_delta() == (0, 0)
        assert hooks.consume_wheel_delta() == 0

        # Releasing W during OSK mode stays swallowed and leaves _keys_down empty
        kbd_w = KBDLLHOOKSTRUCT(vkCode=ord("W"), flags=0)
        assert hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_w)) == 1
        assert len(hooks.get_keys_pressed()) == 0


class TestLiveGameplayBugFixes:
    """Regression tests for Precision Touchpad fallback, O(1) hooks, and focus grace period."""

    def test_wm_mousemove_fallback_when_raw_input_unregistered_or_inactive(self) -> None:
        """WM_MOUSEMOVE accumulates fallback deltas vs _center_pt until Raw Input delivers deltas."""
        hooks = InputHooks(allow_any_window=True)

        def fake_metrics(n: int) -> int:
            if n in (0, 78):
                return 1920
            if n in (1, 79):
                return 1080
            return 0

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x1000),
            patch.object(input_hooks._user32, "GetSystemMetrics", side_effect=fake_metrics),
            patch.object(input_hooks._user32, "SetCursorPos", return_value=True),
            patch.object(input_hooks._user32, "ClipCursor", return_value=True),
            patch.object(input_hooks._user32, "GetCursorPos", return_value=False),
        ):
            hooks.activate()

        assert hooks._center_pt == (960, 540)
        assert hooks._last_raw_input_time == 0.0

        ms = MSLLHOOKSTRUCT()
        ms.flags = 0

        # 1. Raw Input unregistered -> WM_MOUSEMOVE uses fallback delta vs _center_pt
        hooks._raw_input_registered = False
        ms.pt.x = 985
        ms.pt.y = 520
        assert hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms)) == 1
        assert hooks.consume_mouse_delta() == (25, -20)

        # 2. Fast flick (500 < dx <= 1200) clamps to [-500, 500]; teleport (> 1200) is ignored
        ms.pt.x = 1600  # dx = 640 -> clamped to 500
        ms.pt.y = 540
        assert hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms)) == 1
        assert hooks.consume_mouse_delta() == (500, 0)

        ms.pt.x = 2300  # dx = 1340 > 1200 -> ignored
        ms.pt.y = 540
        assert hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms)) == 1
        assert hooks.consume_mouse_delta() == (0, 0)

        # 3. Raw Input registered, but no recent deltas -> fallback works
        hooks._raw_input_registered = True
        hooks._last_raw_input_time = 0.0
        ms.pt.x = 970
        ms.pt.y = 555
        assert hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms)) == 1
        assert hooks.consume_mouse_delta() == (10, 15)

        # 4. Once Raw Input records a non-zero delta, WM_MOUSEMOVE stops double-counting within 150ms
        hooks._record_raw_mouse_delta(8, -4)
        assert hooks._last_raw_input_time > 0.0
        assert hooks.consume_mouse_delta() == (8, -4)

        ms.pt.x = 980
        ms.pt.y = 540
        assert hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms)) == 1
        assert hooks.consume_mouse_delta() == (0, 0)

        # 5. After > 150ms without Raw Input, WM_MOUSEMOVE fallback seamlessly resumes (hybrid USB -> touchpad)
        hooks._last_raw_input_time = time.monotonic() - 0.20
        ms.pt.x = 980
        ms.pt.y = 530
        assert hooks._mouse_ll_proc(0, WM_MOUSEMOVE, ctypes.addressof(ms)) == 1
        assert hooks.consume_mouse_delta() == (20, -10)

    def test_raw_input_setup_failures_log_warnings(self, caplog: Any) -> None:
        """CreateWindowExW and RegisterRawInputDevices failures emit clear warnings."""
        hooks = InputHooks()
        with (
            caplog.at_level(logging.WARNING, logger="input_hooks"),
            patch.object(input_hooks._user32, "RegisterClassExW", return_value=1),
            patch.object(input_hooks._user32, "CreateWindowExW", return_value=0),
            patch.object(input_hooks._kernel32, "GetLastError", return_value=5),
        ):
            hooks._register_and_create_raw_window(1)
        assert any("CreateWindowExW failed" in r.message for r in caplog.records)
        assert hooks._raw_input_registered is False

        caplog.clear()
        with (
            caplog.at_level(logging.WARNING, logger="input_hooks"),
            patch.object(input_hooks._user32, "RegisterClassExW", return_value=1),
            patch.object(input_hooks._user32, "CreateWindowExW", return_value=1234),
            patch.object(input_hooks._user32, "RegisterRawInputDevices", return_value=0),
            patch.object(input_hooks._kernel32, "GetLastError", return_value=87),
        ):
            hooks._register_and_create_raw_window(1)
        assert any("RegisterRawInputDevices failed" in r.message for r in caplog.records)
        assert hooks._raw_input_registered is False

    def test_keyboard_ll_proc_has_no_getasynckeystate_or_sync_win32_fg_calls(self) -> None:
        """_keyboard_ll_proc must stay O(1) with zero GetAsyncKeyState or sync foreground queries."""
        src = inspect.getsource(InputHooks._keyboard_ll_proc)
        assert "GetAsyncKeyState" not in src
        assert "self.activate(" not in src
        assert "_is_browser_foreground(" not in src
        assert "_is_target_foreground(" not in src

        hooks = InputHooks(allow_any_window=True)
        hooks._active = True

        kbd_ctrl = KBDLLHOOKSTRUCT(vkCode=input_hooks.VK_LCONTROL, flags=0)
        kbd_up = KBDLLHOOKSTRUCT(vkCode=input_hooks.VK_UP, flags=0)
        kbd_f7 = KBDLLHOOKSTRUCT(vkCode=VK_F7, flags=0)

        with (
            patch.object(
                input_hooks._user32,
                "GetAsyncKeyState",
                side_effect=AssertionError("GetAsyncKeyState must not be called"),
            ),
            patch.object(
                hooks,
                "_is_browser_foreground",
                side_effect=AssertionError("_is_browser_foreground must not be called"),
            ),
            patch.object(
                hooks,
                "_is_target_foreground",
                side_effect=AssertionError("_is_target_foreground must not be called"),
            ),
            patch.object(
                hooks,
                "activate",
                side_effect=AssertionError("activate must not be called synchronously"),
            ),
        ):
            # Ctrl+Up works strictly through locked _keys_down state
            assert hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_ctrl)) == 1
            assert hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_up)) == 1
            assert hooks.consume_sensitivity_step() == 1
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_up))
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_ctrl))
            assert hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_f7)) == 1

    def test_process_pending_actions_atomic_and_recenter_rechecks_foreground(self) -> None:
        """Queued F8 toggles execute at most once, and clutch recenter rechecks foreground off-hook."""
        hooks = InputHooks(allow_any_window=True)
        kbd_f8 = KBDLLHOOKSTRUCT(vkCode=VK_F8, flags=0)

        with (
            patch.object(hooks, "activate") as mock_activate,
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=0),
        ):
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd_f8))
            hooks.process_pending_actions()
            hooks.process_pending_actions()
            mock_activate.assert_called_once()

        # Fast ~ click where focus switched before refresh_foreground_cache() ran
        hooks._active = True
        hooks._target_hwnd = 0x1000
        hooks._target_pid = 2000
        hooks._center_pt = (960, 540)
        hooks._fg_is_allowed = True
        hooks._clutch_active = True
        hooks._clutch_held = True

        kbd_up = KBDLLHOOKSTRUCT(vkCode=VK_OEM_3, flags=0)
        assert hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd_up)) == 1
        assert hooks._recenter_requested is True

        with (
            patch.object(hooks, "_is_target_foreground", return_value=False),
            patch.object(input_hooks._user32, "SetCursorPos") as mock_set_cursor,
            patch.object(input_hooks._user32, "ClipCursor") as mock_clip,
        ):
            hooks.process_pending_actions()
            assert hooks.active is False
            mock_set_cursor.assert_not_called()
            mock_clip.assert_called_with(None)

    def test_check_foreground_window_null_hwnd_grace_and_reset(self) -> None:
        """Transient null HWND glitches tolerate 2 checks, reset on recovery, and deactivate on 3rd."""
        hooks = InputHooks(allow_any_window=True)
        hooks._active = True
        hooks._target_hwnd = 0x1234

        with patch.object(input_hooks._user32, "GetForegroundWindow", side_effect=[0, 0, 0x1234]):
            assert hooks.check_foreground_window() is True
            assert hooks.check_foreground_window() is True
            assert hooks.check_foreground_window() is True
            assert hooks.active is True
            assert hooks._null_hwnd_streak == 0

        # Non-allowed process still deactivates immediately on check 1
        hooks_allow = InputHooks()
        hooks_allow._active = True
        hooks_allow._target_hwnd = 0x1234
        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x5678),
            patch.object(input_hooks._user32, "GetWindowThreadProcessId"),
            patch("input_hooks.get_process_image_name", return_value="notepad.exe"),
        ):
            assert hooks_allow.check_foreground_window() is False
            assert hooks_allow.active is False

    def test_last_hook_event_time_and_health_watchdog(self) -> None:
        """Hook callbacks update last_hook_event_time and check_hook_health deactivates dead hooks."""
        hooks = InputHooks()
        assert hooks.last_hook_event_time == 0.0

        kbd = KBDLLHOOKSTRUCT(vkCode=ord("W"), flags=0)
        with patch.object(input_hooks._user32, "CallNextHookEx", return_value=0):
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
        t1 = hooks.last_hook_event_time
        assert t1 > 0.0

        hooks._active = True
        assert hooks.check_hook_health() is False
        assert hooks.active is False

    def test_activate_centers_cursor_synchronously_before_getcursorpos(self) -> None:
        """activate() runs SetCursorPos before reading GetCursorPos even when _worker_thread is alive."""
        hooks = InputHooks(allow_any_window=True)
        mock_worker = MagicMock()
        mock_worker.is_alive.return_value = True
        hooks._worker_thread = mock_worker

        cursor_pos = [100, 100]  # Starts far off-center!

        def fake_metrics(n: int) -> int:
            if n in (0, 78):
                return 1920
            if n in (1, 79):
                return 1080
            return 0

        def fake_set_cursor(x: int, y: int) -> int:
            cursor_pos[0] = x
            cursor_pos[1] = y
            return 1

        def fake_get_cursor(pt_ref: Any) -> int:
            obj = getattr(pt_ref, "_obj", getattr(pt_ref, "contents", pt_ref))
            obj.x = cursor_pos[0]
            obj.y = cursor_pos[1]
            return 1

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0x1000),
            patch.object(input_hooks._user32, "GetSystemMetrics", side_effect=fake_metrics),
            patch.object(input_hooks._user32, "SetCursorPos", side_effect=fake_set_cursor),
            patch.object(input_hooks._user32, "GetCursorPos", side_effect=fake_get_cursor),
            patch.object(input_hooks._user32, "ClipCursor", return_value=True),
        ):
            hooks.activate()

        assert hooks._center_pt == (960, 540)
        assert hooks._last_pt == (960, 540)

    def test_rapid_double_f8_preserves_xor_toggle_parity(self) -> None:
        """Two rapid F8 taps before process_pending_actions() drains cancel out via XOR parity."""
        hooks = InputHooks(allow_any_window=True)
        kbd = KBDLLHOOKSTRUCT(vkCode=VK_F8, flags=0)

        with (
            patch.object(hooks, "activate") as mock_activate,
            patch.object(input_hooks._user32, "CallNextHookEx", return_value=0),
        ):
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
            hooks._keyboard_ll_proc(0, WM_KEYDOWN, ctypes.addressof(kbd))
            hooks._keyboard_ll_proc(0, WM_KEYUP, ctypes.addressof(kbd))
            assert hooks._toggle_requested is False
            hooks.process_pending_actions()
            mock_activate.assert_not_called()

    def test_proc_name_cache_is_bounded_and_prunes_expired(self) -> None:
        """_PROC_NAME_CACHE stays bounded at <= 256 entries across > 256 transient PIDs."""
        input_hooks._PROC_NAME_CACHE.clear()
        try:
            with (
                patch.object(input_hooks._kernel32, "OpenProcess", return_value=1),
                patch.object(input_hooks._kernel32, "CloseHandle", return_value=1),
                patch.object(
                    input_hooks._kernel32,
                    "QueryFullProcessImageNameW",
                    side_effect=lambda _h, _f, buf, sz: (
                        setattr(buf, "value", "C:\\Windows\\notepad.exe") or True
                    ),
                ),
            ):
                for pid in range(1, 320):
                    assert input_hooks.get_process_image_name(pid) == "notepad.exe"
                    assert len(input_hooks._PROC_NAME_CACHE) <= 256
        finally:
            input_hooks._PROC_NAME_CACHE.clear()


