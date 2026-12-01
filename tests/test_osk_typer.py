"""Unit tests for Xbox OSK typer navigation, pathing, timings, and shortcuts."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import vgamepad_compat  # noqa: F401  # isort: skip
import vgamepad as vg

from main import run_mapper
from osk_typer import OskNavigator, OskState


class TestOskGridAndPathing:
    """Validate grid layout, coordinate lookup, and D-pad path calculations."""

    def test_initial_cursor_position(self) -> None:
        nav = OskNavigator()
        assert nav.cursor == (1, 0)  # Starts at 'q'
        assert nav.row == 1
        assert nav.col == 0

    def test_char_coordinates(self) -> None:
        assert OskNavigator.get_char_pos("1") == (0, 0)
        assert OskNavigator.get_char_pos("0") == (0, 9)
        assert OskNavigator.get_char_pos("q") == (1, 0)
        assert OskNavigator.get_char_pos("p") == (1, 9)
        assert OskNavigator.get_char_pos("a") == (2, 0)
        assert OskNavigator.get_char_pos("'") == (2, 9)
        assert OskNavigator.get_char_pos("z") == (3, 0)
        assert OskNavigator.get_char_pos("-") == (3, 9)
        assert OskNavigator.get_char_pos(",") == (3, 7)
        assert OskNavigator.get_char_pos(".") == (3, 8)

    def test_case_insensitive_char_lookup(self) -> None:
        assert OskNavigator.get_char_pos("Q") == (1, 0)
        assert OskNavigator.get_char_pos("A") == (2, 0)
        assert OskNavigator.get_char_pos("Z") == (3, 0)

    def test_invalid_char_lookup_raises(self) -> None:
        with pytest.raises(ValueError, match="not found"):
            OskNavigator.get_char_pos("@")

    def test_calculate_dpad_moves_vertical_first(self) -> None:
        nav = OskNavigator()
        # From 'q' (1, 0) to 'm' (3, 6): 2 Down, 6 Right
        moves = nav.calculate_dpad_moves("q", "m")
        expected = [
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
        ]
        assert moves == expected

    def test_calculate_dpad_moves_up_and_left(self) -> None:
        nav = OskNavigator()
        # From 'm' (3, 6) to '1' (0, 0): 3 Up, 6 Left
        moves = nav.calculate_dpad_moves((3, 6), (0, 0))
        expected = [
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
        ]
        assert moves == expected

    def test_calculate_path_with_button_a(self) -> None:
        nav = OskNavigator()
        path = nav.calculate_path("q", "w", include_a=True)
        assert path == [
            vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
            vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
        ]

    def test_same_position_path(self) -> None:
        nav = OskNavigator()
        path = nav.calculate_path("q", "q", include_a=True)
        assert path == [vg.XUSB_BUTTON.XUSB_GAMEPAD_A]


class TestHardwareShortcuts:
    """Validate Space (Y), Backspace (X), and Enter/Submit (START) hardware shortcuts."""

    def test_space_shortcut(self) -> None:
        nav = OskNavigator()
        actions = nav.get_actions_for_char(" ")
        assert actions == [vg.XUSB_BUTTON.XUSB_GAMEPAD_Y]
        assert nav.cursor == (1, 0)  # Cursor unchanged

    def test_backspace_shortcut(self) -> None:
        nav = OskNavigator()
        actions = nav.get_actions_for_char("\b")
        assert actions == [vg.XUSB_BUTTON.XUSB_GAMEPAD_X]
        assert nav.cursor == (1, 0)  # Cursor unchanged

    def test_enter_shortcut(self) -> None:
        nav = OskNavigator()
        actions = nav.get_actions_for_char("\r")
        assert actions == [vg.XUSB_BUTTON.XUSB_GAMEPAD_START]

        actions_newline = nav.get_actions_for_char("\n")
        assert actions_newline == [vg.XUSB_BUTTON.XUSB_GAMEPAD_START]


class TestHoldTimesAndReleaseGaps:
    """Validate 40 ms hold duration and 40 ms inter-key release gap state machine."""

    def test_single_action_timing_lifecycle(self) -> None:
        nav = OskNavigator(hold_duration=0.040, gap_duration=0.040)
        mock_gamepad = MagicMock()

        # Enqueue space shortcut
        nav.enqueue_key(" ")
        assert nav.is_busy() is True
        assert nav.state == OskState.IDLE

        # Step 1: Start action -> transitions to HOLD, presses Y
        busy = nav.step(mock_gamepad, 0.010)
        assert busy is True
        assert nav.state == OskState.HOLD
        assert nav.timer == pytest.approx(0.010)
        mock_gamepad.press_button.assert_called_with(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)
        mock_gamepad.release_button.assert_not_called()

        # Step 2: Still in HOLD (total 0.030s < 0.040s)
        nav.step(mock_gamepad, 0.020)
        assert nav.state == OskState.HOLD
        assert nav.timer == pytest.approx(0.030)
        mock_gamepad.release_button.assert_not_called()

        # Step 3: Advance past 0.040s hold -> releases Y, enters GAP with timer reset
        nav.step(mock_gamepad, 0.020)
        assert nav.state == OskState.GAP
        mock_gamepad.release_button.assert_called_with(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)
        assert nav.timer == pytest.approx(0.0)

        # Step 4: Advance past 0.040s gap -> action finishes, returns to IDLE
        busy = nav.step(mock_gamepad, 0.040)
        assert busy is False
        assert nav.state == OskState.IDLE
        assert nav.is_busy() is False

    def test_submit_signalling(self) -> None:
        nav = OskNavigator(hold_duration=0.040, gap_duration=0.040)
        mock_gamepad = MagicMock()

        nav.enqueue_key("\r")
        assert nav.has_submitted() is False

        # Step through hold and gap (0.080s total)
        nav.step(mock_gamepad, 0.040)
        assert nav.has_submitted() is True
        nav.step(mock_gamepad, 0.040)
        assert nav.is_busy() is False

    def test_full_character_navigation_execution(self) -> None:
        nav = OskNavigator(hold_duration=0.040, gap_duration=0.040)
        mock_gamepad = MagicMock()

        # 'w' is at (1, 1), from 'q' (1, 0) this requires:
        # 1. DPAD_RIGHT (hold 40ms, gap 40ms)
        # 2. A (hold 40ms, gap 40ms)
        nav.enqueue_key("w")
        assert nav.cursor == (1, 0)

        # Execute DPAD_RIGHT (HOLD 40ms -> GAP 40ms)
        nav.step(mock_gamepad, 0.040)
        assert nav.state == OskState.GAP
        nav.step(mock_gamepad, 0.040)
        assert nav.cursor == (1, 1)  # Cursor updated to intermediate step
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT)

        # Execute A (HOLD 40ms -> GAP 40ms)
        nav.step(mock_gamepad, 0.040)
        nav.step(mock_gamepad, 0.040)
        assert nav.cursor == (1, 1)  # Cursor settled at 'w'
        assert nav.is_busy() is False
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)

    def test_reset_clears_everything(self) -> None:
        nav = OskNavigator()
        mock_gamepad = MagicMock()

        nav.enqueue_text("hello\r")
        nav.step(mock_gamepad, 0.020)  # Mid-action
        assert nav.is_busy() is True

        nav.reset(gamepad=mock_gamepad)
        assert nav.is_busy() is False
        assert nav.cursor == (1, 0)
        assert nav.has_submitted() is False
        assert nav.queue == []
        mock_gamepad.release_button.assert_called()

    def test_consecutive_identical_dpad_steps_enforce_40ms_hold_and_gap(self) -> None:
        """Moving from 'q' (1,0) to 'e' (1,2) requires two DPAD_RIGHT presses separated by >= 40 ms release gap."""
        nav = OskNavigator(hold_duration=0.040, gap_duration=0.040)
        mock_gamepad = MagicMock()
        events: list[tuple[str, Any]] = []
        mock_gamepad.press_button.side_effect = lambda *, button: events.append(("press", button))
        mock_gamepad.release_button.side_effect = lambda *, button: events.append(("release", button))

        nav.enqueue_key("e")
        # Run 250 Hz ticks (dt = 0.004s):
        # Step 1 (Right 1): hold 10 ticks (40ms), gap 10 ticks (40ms)
        # Step 2 (Right 2): hold 10 ticks (40ms), gap 10 ticks (40ms)
        # Step 3 (A):       hold 10 ticks (40ms), gap 10 ticks (40ms)
        release_idx = -1
        second_press_idx = -1
        for tick in range(65):
            nav.step(mock_gamepad, 0.004)
            if len(events) == 2 and release_idx == -1:
                release_idx = tick  # First DPAD_RIGHT released at 40ms
            if len(events) == 3 and second_press_idx == -1:
                second_press_idx = tick  # Second DPAD_RIGHT pressed after 40ms gap

        assert nav.is_busy() is False
        assert nav.cursor == (1, 2)
        assert events == [
            ("press", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT),
            ("release", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT),
            ("press", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT),
            ("release", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT),
            ("press", vg.XUSB_BUTTON.XUSB_GAMEPAD_A),
            ("release", vg.XUSB_BUTTON.XUSB_GAMEPAD_A),
        ]
        # 10 ticks * 4ms = 40ms gap between first release and second press
        assert (second_press_idx - release_idx) * 0.004 >= 0.040


class TestOskMainLoopIntegration:
    """Validate OSK mode entry/exit HUD sync and input resets inside run_mapper()."""

    def test_osk_exit_via_f6_or_esc_clears_hud_and_resets_held_inputs(self) -> None:
        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad"),
            patch("main.InputHookManager") as mock_hooks_cls,
            patch("main.HighResTimer") as mock_timer_cls,
            patch("main.StatusOverlay") as mock_overlay_cls,
        ):
            hooks_inst = mock_hooks_cls.return_value
            hooks_inst.is_healthy = True
            hooks_inst.active = True
            hooks_inst.clutch_active = False
            hooks_inst.consume_profile_cycle.return_value = False
            hooks_inst.consume_stick_swap.return_value = False
            hooks_inst.consume_wake_pulse.return_value = False
            hooks_inst.consume_sensitivity_step.return_value = 0
            hooks_inst.check_foreground_window.return_value = True
            hooks_inst.consume_mouse_delta.return_value = (0, 0)
            hooks_inst.get_keys_pressed.return_value = set()
            hooks_inst.get_mouse_buttons.return_value = (False, False, False, False, False)
            hooks_inst.consume_wheel_delta.return_value = 0
            hooks_inst.consume_osk_keys.return_value = []
            hooks_inst.osk_epoch = 1

            # Tick 1: OSK active -> Tick 2: OSK exited via F6/Esc -> Tick 3: stop
            osk_states = [True, False]
            hooks_inst.is_osk_mode.side_effect = lambda: osk_states[0] if osk_states else False

            tick = 0

            def fake_wait() -> float:
                nonlocal tick
                tick += 1
                if tick == 2 and osk_states:
                    osk_states.pop(0)
                elif tick > 2:
                    raise KeyboardInterrupt
                return 0.004

            mock_timer_cls.return_value.wait.side_effect = fake_wait

            with patch("time.sleep"):
                assert run_mapper(["--profile", "Shooter"]) == 0

            overlay_inst = mock_overlay_cls.return_value
            osk_flags = [call.kwargs.get("osk_active") for call in overlay_inst.update.call_args_list]
            assert True in osk_flags
            assert osk_flags[-1] is False
            assert hooks_inst.reset_held_inputs.call_count >= 2

    def test_default_first_action_hold_exceeds_30hz_webrtc_period(self) -> None:
        """Default OskNavigator hold duration stays >= 40 ms even on the first IDLE->HOLD step."""
        nav = OskNavigator()
        events: list[tuple[str, float, Any]] = []
        t = 0.0
        mock_gamepad = MagicMock()
        mock_gamepad.press_button.side_effect = lambda *, button: events.append(("press", t, button))
        mock_gamepad.release_button.side_effect = lambda *, button: events.append(
            ("release", t, button)
        )

        # Enqueue 'g' (requires initial DPAD_DOWN from (1, 0) -> (2, 0)) at 125 Hz (8 ms ticks)
        nav.enqueue_key("g")
        for _ in range(150):
            nav.step(mock_gamepad, 0.008)
            t += 0.008
            if not nav.is_busy():
                break

        assert events[0][0] == "press"
        assert events[1][0] == "release"
        first_duration = events[1][1] - events[0][1]
        # Must exceed 33.33 ms (30 Hz WebRTC frame interval)
        assert first_duration >= 0.040

    def test_large_dt_stall_caps_at_single_transition(self) -> None:
        """A 250 ms GC/thermal stall transitions at most once per step() without 0 ms pulses."""
        nav = OskNavigator(hold_duration=0.050, gap_duration=0.050)
        mock_gamepad = MagicMock()
        events: list[tuple[str, Any]] = []
        mock_gamepad.press_button.side_effect = lambda *, button: events.append(("press", button))
        mock_gamepad.release_button.side_effect = lambda *, button: events.append(
            ("release", button)
        )

        # 'w' requires DPAD_RIGHT then A
        nav.enqueue_key("w")

        # Tick 1: 250 ms stall from IDLE -> presses DPAD_RIGHT, releases DPAD_RIGHT, stops in GAP!
        # Must NOT press or release A in the same tick!
        nav.step(mock_gamepad, 0.250)
        assert nav.state == OskState.GAP
        assert events == [
            ("press", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT),
            ("release", vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT),
        ]

        # Tick 2: another 250 ms stall in GAP -> transitions GAP->HOLD and presses A, stops in HOLD!
        nav.step(mock_gamepad, 0.250)
        assert nav.state == OskState.HOLD
        assert events[-1] == ("press", vg.XUSB_BUTTON.XUSB_GAMEPAD_A)

        # Tick 3: normal 50 ms step releases A
        nav.step(mock_gamepad, 0.050)
        assert nav.state == OskState.GAP
        assert events[-1] == ("release", vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
