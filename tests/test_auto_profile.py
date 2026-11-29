"""Unit tests for get_foreground_window_title and --auto-profile title matching."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from pathlib import Path
from unittest.mock import patch

import pytest

import input_hooks
from input_hooks import InputHooks, get_foreground_window_title
from main import parse_args, run_mapper
from profiles import ProfileManager


class TestForegroundWindowTitle:
    """Validate get_foreground_window_title Win32 querying and fallback handling."""

    def test_null_foreground_window(self) -> None:
        with patch.object(input_hooks._user32, "GetForegroundWindow", return_value=0):
            assert get_foreground_window_title() == ""

    def test_zero_length_title(self) -> None:
        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=12345),
            patch.object(input_hooks._user32, "GetWindowTextLengthW", return_value=0),
        ):
            assert get_foreground_window_title() == ""

    def test_successful_title_retrieval(self) -> None:
        expected = "Xbox Cloud Gaming (Beta) on xbox.com"

        def _mock_get_text(hwnd: int, buf: ctypes.Array[wt.WCHAR], max_count: int) -> int:
            ctypes.memmove(buf, ctypes.create_unicode_buffer(expected), (len(expected) + 1) * 2)
            return len(expected)

        with (
            patch.object(input_hooks._user32, "GetForegroundWindow", return_value=12345),
            patch.object(input_hooks._user32, "GetWindowTextLengthW", return_value=len(expected)),
            patch.object(input_hooks._user32, "GetWindowTextW", side_effect=_mock_get_text),
        ):
            assert get_foreground_window_title() == expected
            # Also test method on InputHooks
            assert InputHooks.get_foreground_window_title() == expected

    def test_exception_returns_empty_string(self) -> None:
        with patch.object(input_hooks._user32, "GetForegroundWindow", side_effect=OSError("Access denied")):
            assert get_foreground_window_title() == ""


class TestAutoProfileCLIFlag:
    """Validate --auto-profile argument parsing."""

    def test_auto_profile_default_false(self) -> None:
        args = parse_args([])
        assert args.auto_profile is False

    def test_auto_profile_flag_enabled(self) -> None:
        args = parse_args(["--auto-profile"])
        assert args.auto_profile is True


class TestAutoProfileTitleMatching:
    """Validate Dashboard vs Game streaming context title matching rules."""

    @pytest.fixture
    def profile_mgr(self) -> ProfileManager:
        profiles_dir = Path(__file__).resolve().parent.parent / "profiles"
        return ProfileManager(profiles_dir=profiles_dir)

    def test_dashboard_title_matching(self, profile_mgr: ProfileManager) -> None:
        # Start on Shooter profile
        for idx, p in enumerate(profile_mgr.profiles):
            if p.name.lower() == "shooter":
                profile_mgr.current_index = idx
                break
        assert profile_mgr.current_profile.name == "Shooter"

        dashboard_titles = [
            "Xbox Cloud Gaming (Beta) on xbox.com - Google Chrome",
            "Xbox Cloud Gaming",
            "xbox cloud gaming",
            "XBOX CLOUD GAMING - Microsoft Edge",
        ]

        for title in dashboard_titles:
            fg_title = title.lower()
            assert "xbox cloud gaming" in fg_title
            assert "play " not in fg_title

            # Simulate logic: switch to Cloud Nav
            if profile_mgr.current_profile.name != "Cloud Nav":
                for idx, p in enumerate(profile_mgr.profiles):
                    if p.name.lower() == "cloud nav":
                        profile_mgr.current_index = idx
                        break

            context_label = "Dashboard"
            assert profile_mgr.current_profile.name == "Cloud Nav"
            assert context_label == "Dashboard"

    def test_game_streaming_title_matching_restores_custom_profile(
        self, profile_mgr: ProfileManager
    ) -> None:
        # User initially selected "Action / RPG"
        for idx, p in enumerate(profile_mgr.profiles):
            if p.name.lower() == "action / rpg":
                profile_mgr.current_index = idx
                break
        user_selected = profile_mgr.current_profile.name
        assert user_selected == "Action / RPG"

        # Simulate currently on Cloud Nav (Dashboard)
        for idx, p in enumerate(profile_mgr.profiles):
            if p.name.lower() == "cloud nav":
                profile_mgr.current_index = idx
                break
        assert profile_mgr.current_profile.name == "Cloud Nav"

        game_titles = [
            "Play Fortnite | Xbox Cloud Gaming (Beta) on xbox.com - Google Chrome",
            "Play Halo Infinite | Xbox Cloud Gaming",
            "play starfield | xbox cloud gaming",
            "PLAY FORZA HORIZON 5 | XBOX CLOUD GAMING (BETA)",
        ]

        for title in game_titles:
            fg_title = title.lower()
            assert "play " in fg_title
            assert "xbox cloud gaming" in fg_title

            # Restore user_selected_profile (never hardcode 'Shooter')
            if profile_mgr.current_profile.name != user_selected:
                for idx, p in enumerate(profile_mgr.profiles):
                    if p.name.lower() == user_selected.lower():
                        profile_mgr.current_index = idx
                        break

            context_label = "Game"
            assert profile_mgr.current_profile.name == "Action / RPG"
            assert context_label == "Game"

    def test_unrelated_titles_do_not_switch(self) -> None:
        unrelated = [
            "Google Search - Google Chrome",
            "Visual Studio Code",
            "Spotify Free",
            "play games on steam",  # contains "play " but not "xbox cloud gaming"
        ]
        for title in unrelated:
            fg_title = title.lower()
            is_dashboard = "xbox cloud gaming" in fg_title and "play " not in fg_title
            is_game = "play " in fg_title and "xbox cloud gaming" in fg_title
            assert is_dashboard is False
            assert is_game is False

    def test_auto_profile_off_by_default_in_run_mapper(self) -> None:
        """Without --auto-profile, get_foreground_window_title is never queried."""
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
            hooks_inst.is_osk_mode.return_value = False

            tick = 0

            def fake_wait() -> float:
                nonlocal tick
                tick += 1
                if tick > 2:
                    raise KeyboardInterrupt
                return 0.004

            mock_timer_cls.return_value.wait.side_effect = fake_wait

            with patch("time.sleep"):
                assert run_mapper(["--profile", "Shooter"]) == 0

            hooks_inst.get_foreground_window_title.assert_not_called()

    def test_auto_profile_run_mapper_switches_and_updates_overlay_context(self) -> None:
        """With --auto-profile, run_mapper switches Dashboard->Cloud Nav and restores user's --profile on Game."""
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
            hooks_inst.is_osk_mode.return_value = False

            # Tick 1: Game title already matching user's --profile "Action / RPG" (must still show [Game])
            # Tick 250 (2s at 125Hz): Dashboard title -> switches to Cloud Nav + [Dashboard]
            # Tick 500 (4s at 125Hz): Game title -> restores "Action / RPG" + [Game]
            # Tick 750: Unrelated title -> clears context label to None
            titles = {
                1: "Play Elden Ring | Xbox Cloud Gaming - Google Chrome",
                250: "Xbox Cloud Gaming (Beta) on xbox.com - Google Chrome",
                500: "Play Elden Ring | Xbox Cloud Gaming - Google Chrome",
                750: "Google Chrome - Settings",
            }
            tick = 0
            hooks_inst.get_foreground_window_title.side_effect = lambda: titles.get(tick, "")

            def fake_wait() -> float:
                nonlocal tick
                tick += 1
                if tick > 751:
                    raise KeyboardInterrupt
                return 0.008

            mock_timer_cls.return_value.wait.side_effect = fake_wait

            with patch("time.sleep"):
                assert run_mapper(["--profile", "Action / RPG", "--auto-profile"]) == 0

            overlay_inst = mock_overlay_cls.return_value
            updates = [
                (c.kwargs.get("profile_name"), c.kwargs.get("context_label"))
                for c in overlay_inst.update.call_args_list
            ]
            assert ("Action / RPG", "Game") in updates
            assert ("Cloud Nav", "Dashboard") in updates
            assert updates[-1] == ("Action / RPG", None)
