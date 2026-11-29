"""Comprehensive tests for SEC-01 through SEC-05 and GAM-01 through GAM-04 hardening."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import driver_check
import main as main_mod
from input_hooks import (
    DEFAULT_TARGET_PROCESSES,
    InputHookManager,
    _enable_per_monitor_dpi_awareness,
    _get_system_directory,
)
from main import (
    check_xinput_slot_occupied,
    get_profiles_dir,
    replug_controller,
    run_mapper,
)
from profiles import ProfileManager, StickConfig
from stick_mapper import MouseToStickMapper

# ── SEC-01: System Directory & DLL Hijacking Protection ──────────────────


class TestSEC01DLLSearchHardening:
    def test_get_system_directory_returns_system32(self) -> None:
        sys_dir = _get_system_directory()
        assert sys_dir.is_dir()
        assert sys_dir.name.lower() == "system32"

    def test_dpi_awareness_uses_load_library_system32_search(self) -> None:
        """Verify _enable_per_monitor_dpi_awareness loads shcore.dll using winmode 0x00000800."""
        with (
            patch("ctypes.WinDLL") as mock_windll,
            patch("input_hooks._user32.SetProcessDpiAwarenessContext", side_effect=AttributeError),
            patch("ctypes.windll.user32.SetProcessDPIAware", create=True),
        ):
            mock_shcore = MagicMock()
            mock_windll.return_value = mock_shcore
            mock_shcore.SetProcessDpiAwareness.return_value = 0

            _enable_per_monitor_dpi_awareness()

            # Verify WinDLL was called with shcore.dll and winmode=0x00000800
            assert mock_windll.call_count >= 1
            call_args, call_kwargs = mock_windll.call_args
            assert "shcore.dll" in str(call_args[0])
            assert call_kwargs.get("winmode") == 0x00000800


# ── SEC-03: Process Allowlist & Anti-Cheat Protection ────────────────────


class TestSEC03ProcessAllowlist:
    def test_default_target_processes_set(self) -> None:
        expected = {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "xboxpcapp.exe"}
        assert frozenset(expected) == DEFAULT_TARGET_PROCESSES

    def test_activation_refused_for_unapproved_process(self) -> None:
        hooks = InputHookManager(
            target_process_allowlist=DEFAULT_TARGET_PROCESSES,
            allow_any_window=False,
        )
        with (
            patch("input_hooks._user32.GetForegroundWindow", return_value=12345),
            patch(
                "input_hooks._user32.GetWindowThreadProcessId",
                side_effect=lambda hwnd, pid_ref: pid_ref._obj.__setattr__("value", 9999),
            ),
            patch("input_hooks.get_process_image_name", return_value="notepad.exe"),
        ):
            hooks.activate()
            assert not hooks.active
            assert hooks.consume_blocked_process() == "notepad.exe"
            assert hooks.consume_blocked_process() is None

    def test_activation_allowed_for_whitelisted_process(self) -> None:
        hooks = InputHookManager(
            target_process_allowlist=DEFAULT_TARGET_PROCESSES,
            allow_any_window=False,
        )
        with (
            patch("input_hooks._user32.GetForegroundWindow", return_value=12345),
            patch(
                "input_hooks._user32.GetWindowThreadProcessId",
                side_effect=lambda hwnd, pid_ref: pid_ref._obj.__setattr__("value", 9999),
            ),
            patch("input_hooks.get_process_image_name", return_value="msedge.exe"),
            patch.object(hooks, "_dispatch_win32_call"),
        ):
            hooks.activate()
            assert hooks.active

    def test_allow_any_window_flag_permits_unapproved_process(self) -> None:
        hooks = InputHookManager(
            target_process_allowlist=DEFAULT_TARGET_PROCESSES,
            allow_any_window=True,
        )
        with (
            patch("input_hooks._user32.GetForegroundWindow", return_value=12345),
            patch(
                "input_hooks._user32.GetWindowThreadProcessId",
                side_effect=lambda hwnd, pid_ref: pid_ref._obj.__setattr__("value", 9999),
            ),
            patch("input_hooks.get_process_image_name", return_value="game.exe"),
            patch.object(hooks, "_dispatch_win32_call"),
        ):
            hooks.activate()
            assert hooks.active

    def test_check_foreground_window_auto_deactivates_on_window_switch(self) -> None:
        hooks = InputHookManager(
            target_process_allowlist=DEFAULT_TARGET_PROCESSES,
            allow_any_window=False,
        )
        with (
            patch("input_hooks._user32.GetForegroundWindow", return_value=12345),
            patch(
                "input_hooks._user32.GetWindowThreadProcessId",
                side_effect=lambda hwnd, pid_ref: pid_ref._obj.__setattr__("value", 9999),
            ),
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
            patch.object(hooks, "_dispatch_win32_call"),
        ):
            hooks.activate()
            assert hooks.active

        # Foreground switches to an unapproved process
        with (
            patch("input_hooks._user32.GetForegroundWindow", return_value=54321),
            patch(
                "input_hooks._user32.GetWindowThreadProcessId",
                side_effect=lambda hwnd, pid_ref: pid_ref._obj.__setattr__("value", 8888),
            ),
            patch("input_hooks.get_process_image_name", return_value="anticheat_game.exe"),
        ):
            assert not hooks.check_foreground_window()
            assert not hooks.active

    def test_activation_refused_when_process_name_empty(self) -> None:
        """Capture refuses to activate when process name cannot be queried (fail closed) (SEC-03)."""
        hooks = InputHookManager(
            target_process_allowlist=DEFAULT_TARGET_PROCESSES,
            allow_any_window=False,
        )
        with (
            patch("input_hooks._user32.GetForegroundWindow", return_value=12345),
            patch(
                "input_hooks._user32.GetWindowThreadProcessId",
                side_effect=lambda hwnd, pid_ref: pid_ref._obj.__setattr__("value", 9999),
            ),
            patch("input_hooks.get_process_image_name", return_value=""),
        ):
            hooks.activate()
            assert not hooks.active
            assert hooks.consume_blocked_process() == "<unknown>"
            assert hooks.consume_blocked_process() is None

    def test_check_foreground_window_auto_deactivates_when_process_name_empty(self) -> None:
        """Capture auto-deactivates when process name cannot be queried (fail closed) (SEC-03)."""
        hooks = InputHookManager(
            target_process_allowlist=DEFAULT_TARGET_PROCESSES,
            allow_any_window=False,
        )
        with (
            patch("input_hooks._user32.GetForegroundWindow", return_value=12345),
            patch(
                "input_hooks._user32.GetWindowThreadProcessId",
                side_effect=lambda hwnd, pid_ref: pid_ref._obj.__setattr__("value", 9999),
            ),
            patch("input_hooks.get_process_image_name", return_value="chrome.exe"),
            patch.object(hooks, "_dispatch_win32_call"),
        ):
            hooks.activate()
            assert hooks.active

        # Foreground switches to an unidentifiable/anti-cheat window
        with (
            patch("input_hooks._user32.GetForegroundWindow", return_value=12345),
            patch(
                "input_hooks._user32.GetWindowThreadProcessId",
                side_effect=lambda hwnd, pid_ref: pid_ref._obj.__setattr__("value", 9999),
            ),
            patch("input_hooks.get_process_image_name", return_value=""),
        ):
            assert not hooks.check_foreground_window()
            assert not hooks.active


# ── SEC-04: Admin Elevation Detection ────────────────────────────────────


class TestSEC04AdminElevationWarning:
    def test_is_admin_detection(self) -> None:
        admin_status = driver_check.is_admin()
        assert isinstance(admin_status, bool)

    def test_admin_warning_output_on_startup(
        self, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
    ) -> None:
        with (
            patch("main.is_admin", return_value=True),
            patch("main.verify_system_requirements", return_value=True),
        ):
            run_mapper(["--check", "--ci"])
            captured = capsys.readouterr()
            assert "Administrator privileges" in captured.err
            assert "UIPI" in captured.err


# ── SEC-05: Driver Version Check & Profiles Dir Resolution ───────────────


class TestSEC05DeploymentHardening:
    def test_check_vigembus_driver_version_ci_mode(self) -> None:
        ok, msg = driver_check.check_vigembus_driver_version(ci_mode=True)
        assert ok

    def test_get_driver_file_version_parsing(self) -> None:
        with (
            patch("sys.platform", "win32"),
            patch("driver_check._get_system_directory", return_value=Path(r"C:\Windows\System32")),
            patch("pathlib.Path.is_file", return_value=True),
        ):
            with patch("driver_check.get_driver_file_version", return_value=(1, 22, 0, 0)):
                ok, msg = driver_check.check_vigembus_driver_version(ci_mode=False)
                assert ok

            with patch("driver_check.get_driver_file_version", return_value=(1, 17, 333, 0)):
                ok, msg = driver_check.check_vigembus_driver_version(ci_mode=False)
                assert not ok
                assert "1.22.0" in msg

    def test_outdated_driver_version_is_non_blocking_warning_in_main_and_driver_check(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """ViGEmBus < 1.22.0 emits a non-blocking warning when driver/service checks pass."""
        outdated_msg = (
            "ViGEmBus driver version 1.17.333.0 is outdated (< 1.22.0).\n"
            "  On Windows 11 with Memory Integrity / HVCI enabled, outdated drivers fail to load."
        )
        with (
            patch("main.check_python_version", return_value=(True, "OK")),
            patch("main.check_architecture", return_value=(True, "OK")),
            patch("main.check_windows_os", return_value=(True, "OK")),
            patch("main.check_vigembus_service", return_value=(True, "OK")),
            patch("main.check_vigembus_driver_version", return_value=(False, outdated_msg)),
            patch("main.check_vgamepad_controller", return_value=(True, "OK")),
        ):
            assert main_mod.verify_system_requirements(ci_mode=False, check_controller=True) is True
            captured = capsys.readouterr()
            assert "[WARN] ViGEmBus driver version:" in captured.err

        with (
            patch("driver_check.is_headless_ci", return_value=False),
            patch("driver_check.check_python_version", return_value=(True, "OK")),
            patch("driver_check.check_architecture", return_value=(True, "OK")),
            patch("driver_check.check_windows_os", return_value=(True, "OK")),
            patch("driver_check.check_vigembus_service", return_value=(True, "OK")),
            patch("driver_check.check_vigembus_driver_version", return_value=(False, outdated_msg)),
            patch("driver_check.check_vgamepad_controller", return_value=(True, "OK")),
        ):
            assert driver_check.main([]) == 0
            captured = capsys.readouterr()
            assert "[!] ViGEmBus driver version" in captured.out

    def test_get_profiles_dir_resolves_existing_directory(self) -> None:
        profiles_dir = get_profiles_dir()
        assert profiles_dir.is_dir()
        assert (profiles_dir / "shooter.json").is_file()

    def test_get_profiles_dir_supports_frozen_meipass(self, tmp_path: Path) -> None:
        fake_meipass = tmp_path / "meipass"
        fake_profiles = fake_meipass / "profiles"
        fake_profiles.mkdir(parents=True)
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "_MEIPASS", str(fake_meipass), create=True),
        ):
            resolved = get_profiles_dir()
            assert resolved == fake_profiles

    def test_main_entry_point_callable(self) -> None:
        """Verify main() entry point exists and is callable per [project.scripts] (SEC-05)."""
        import main as main_mod

        assert hasattr(main_mod, "main")
        assert callable(main_mod.main)

    def test_get_profiles_dir_importlib_resources_fallback(self, tmp_path: Path) -> None:
        """Verify get_profiles_dir correctly resolves package resources when profiles is a subdirectory."""
        fake_pkg_root = tmp_path / "pkg_root"
        fake_profiles = fake_pkg_root / "profiles"
        fake_profiles.mkdir(parents=True)
        (fake_profiles / "shooter.json").write_text("{}", encoding="utf-8")

        mock_resources = MagicMock()
        mock_resources.files.return_value = fake_pkg_root

        orig_is_dir = Path.is_dir

        def fake_is_dir(self: Path) -> bool:
            if self == Path(main_mod.__file__).resolve().parent / "profiles":
                return False
            return orig_is_dir(self)

        with (
            patch.object(sys, "frozen", False, create=True),
            patch("importlib.resources.files", return_value=fake_pkg_root),
            patch.object(Path, "is_dir", fake_is_dir),
        ):
            resolved = get_profiles_dir()
            assert resolved == fake_profiles


# ── GAM-01: Clean Left Stick Blending without Twitch Diversion ───────────


class TestGAM01StickBlending:
    def test_rts_menu_json_profile_has_rts_camera_pan_disabled_on_disk(self) -> None:
        """rts_menu.json on disk has rts_camera_pan false to prevent WASD twitch diversion (GAM-01)."""
        prof = ProfileManager.load_profile(Path("profiles/rts_menu.json"))
        assert prof.stick_config.rts_camera_pan is False

    def test_left_stick_blending_without_rts_camera_pan(self) -> None:
        """When mouse_stick is 'left' and rts_camera_pan is False, mouse + WASD blend cleanly on LS, RS is neutral."""
        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad") as mock_pad_cls,
            patch("main.InputHookManager") as mock_hooks,
            patch("main.HighResTimer") as mock_timer,
            patch("main.get_profiles_dir", return_value=Path("profiles")),
            patch.object(sys, "platform", "win32"),
        ):
            # Load real profile from disk without monkey-patching stick_config
            prof = ProfileManager.load_profile(Path("profiles/rts_menu.json"))
            assert prof.stick_config.rts_camera_pan is False

            pad_instance = mock_pad_cls.return_value
            hooks_inst = mock_hooks.return_value
            hooks_inst.active = True
            hooks_inst.is_healthy = True
            hooks_inst.check_foreground_window.return_value = True
            hooks_inst.consume_profile_cycle.return_value = False
            hooks_inst.consume_stick_swap.return_value = False
            hooks_inst.get_mouse_buttons.return_value = (False, False, False, False, False)
            hooks_inst.consume_wheel_delta.return_value = 0

            # 1-pixel mouse twitch while W is held
            hooks_inst.consume_mouse_delta.return_value = (1, 0)
            hooks_inst.get_keys_pressed.return_value = {87}  # 'W' key

            timer_inst = mock_timer.return_value
            tick_count = 0

            def fake_wait() -> float:
                nonlocal tick_count
                tick_count += 1
                if tick_count > 2:
                    raise KeyboardInterrupt
                return 0.004

            timer_inst.wait.side_effect = fake_wait

            with (
                patch("main.ProfileManager.load_profile", return_value=prof),
                patch("time.sleep"),
            ):
                run_mapper(["--profile", "rts_menu"])

            lj_calls = pad_instance.left_joystick.call_args_list
            rj_calls = pad_instance.right_joystick.call_args_list

            # LS should contain WASD + mouse blended, RS should stay strictly neutral (0, 0)
            assert lj_calls[0][1]["y_value"] == 32767
            assert rj_calls[0][1]["x_value"] == 0
            assert rj_calls[0][1]["y_value"] == 0

    def test_left_stick_with_explicit_rts_camera_pan_diverts_wasd(self) -> None:
        """When rts_camera_pan is True, mouse movement routes WASD to RS for camera panning (GAM-01)."""
        cfg = StickConfig(
            sensitivity=0.05,
            curve_exponent=1.0,
            deadzone_comp=0.0,
            decay_rate=0.8,
            smoothing_alpha=0.8,
            mouse_stick="left",
            rts_camera_pan=True,
        )
        assert cfg.rts_camera_pan is True

        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad") as mock_pad_cls,
            patch("main.InputHookManager") as mock_hooks,
            patch("main.HighResTimer") as mock_timer,
            patch("main.get_profiles_dir", return_value=Path("profiles")),
            patch.object(sys, "platform", "win32"),
        ):
            prof = ProfileManager.load_profile(Path("profiles/rts_menu.json"))
            object.__setattr__(prof, "stick_config", cfg)

            pad_instance = mock_pad_cls.return_value
            hooks_inst = mock_hooks.return_value
            hooks_inst.active = True
            hooks_inst.is_healthy = True
            hooks_inst.check_foreground_window.return_value = True
            hooks_inst.consume_profile_cycle.return_value = False
            hooks_inst.consume_stick_swap.return_value = False
            hooks_inst.get_mouse_buttons.return_value = (False, False, False, False, False)
            hooks_inst.consume_wheel_delta.return_value = 0

            # Mouse movement while W is held
            hooks_inst.consume_mouse_delta.return_value = (10, 0)
            hooks_inst.get_keys_pressed.return_value = {87}  # 'W' key

            timer_inst = mock_timer.return_value
            tick_count = 0

            def fake_wait() -> float:
                nonlocal tick_count
                tick_count += 1
                if tick_count > 2:
                    raise KeyboardInterrupt
                return 0.004

            timer_inst.wait.side_effect = fake_wait

            with (
                patch("main.ProfileManager.load_profile", return_value=prof),
                patch("time.sleep"),
            ):
                run_mapper(["--profile", "rts_menu"])

            rj_calls = pad_instance.right_joystick.call_args_list

            # When rts_camera_pan is True: mouse drives LS, WASD drives RS
            assert rj_calls[0][1]["y_value"] == 32767


# ── GAM-02: Live Sensitivity Step Hotkeys (Ctrl+Up / Ctrl+Down) ──────────


class TestGAM02LiveSensitivity:
    def test_mapper_step_sensitivity(self) -> None:
        mapper = MouseToStickMapper(sensitivity=0.050)
        new_val = mapper.step_sensitivity_up(0.005)
        assert abs(new_val - 0.055) < 1e-6
        assert abs(mapper.sensitivity - 0.055) < 1e-6

        new_val = mapper.step_sensitivity_down(0.005)
        assert abs(new_val - 0.050) < 1e-6

    def test_sensitivity_clamped_bounds(self) -> None:
        mapper = MouseToStickMapper(sensitivity=0.005)
        # Should clamp at 0.005
        new_val = mapper.step_sensitivity_down(0.005)
        assert new_val == 0.005

        mapper.sensitivity = 1.0
        new_val = mapper.step_sensitivity_up(1.0)
        assert new_val == 1.0

    def test_mapper_multi_step_sensitivity(self) -> None:
        """Live sensitivity step adjusts correctly by multiple steps (GAM-02)."""
        mapper = MouseToStickMapper(sensitivity=0.050)
        # Step +2: +0.010 -> 0.060
        new_val = mapper.adjust_sensitivity(2 * 0.005)
        assert abs(new_val - 0.060) < 1e-6
        # Step -3: -0.015 -> 0.045
        new_val = mapper.adjust_sensitivity(-3 * 0.005)
        assert abs(new_val - 0.045) < 1e-6


# ── GAM-03: Half-Trigger Scaling via walk_key ────────────────────────────


class TestGAM03TriggerScaling:
    def test_walk_key_halves_triggers(self) -> None:
        prof = ProfileManager.load_profile(Path("profiles/rts_menu.json"))
        walk_code = prof.wasd.walk_key
        assert walk_code is not None

        mock_pad = MagicMock()
        # Case 1: Space (RT) pressed without walk_key -> 255
        prof.apply_buttons(
            mock_pad,
            keys_pressed={32},  # Space -> RT in rts_menu
            lbutton=False,
            rbutton=False,
            mbutton=False,
            xbutton1=False,
            xbutton2=False,
        )
        assert mock_pad.right_trigger.called
        assert mock_pad.right_trigger.call_args[1]["value"] == 255

        # Case 2: Space (RT) pressed WITH walk_key -> 127 (50%)
        mock_pad.reset_mock()
        prof.apply_buttons(
            mock_pad,
            keys_pressed={32, walk_code},
            lbutton=False,
            rbutton=False,
            mbutton=False,
            xbutton1=False,
            xbutton2=False,
        )
        assert mock_pad.right_trigger.called
        assert mock_pad.right_trigger.call_args[1]["value"] == 127


# ── GAM-04: XInput Slot 0 Occupation Alert & Hot Re-plug ─────────────────


class TestGAM04SlotOccupationAndRecovery:
    def test_check_xinput_slot_occupied_returns_bool(self) -> None:
        res = check_xinput_slot_occupied(0)
        assert isinstance(res, bool)

    def test_replug_controller_reallocates_gamepad(self) -> None:
        class FakeLifecycle:
            def __init__(self) -> None:
                self.gamepad = MagicMock()
                self.vigem_callback = None

        lifecycle = FakeLifecycle()
        with (
            patch("vgamepad.VX360Gamepad") as mock_vg,
            patch("time.sleep"),
        ):
            new_pad = MagicMock()
            mock_vg.return_value = new_pad
            cb = MagicMock()

            ok = replug_controller(lifecycle, callback=cb)
            assert ok
            assert lifecycle.gamepad is new_pad
            new_pad.register_notification.assert_called_once_with(cb)

    def test_inactive_loop_hot_replugs_when_slot0_freed(self) -> None:
        """When Slot 0 becomes free while capture is inactive, mapper hot re-plugs immediately (GAM-04)."""
        import main as main_mod

        def set_pid(hwnd: Any, pid_ref: Any) -> int:
            pid_obj = getattr(pid_ref, "_obj", getattr(pid_ref, "contents", None))
            if pid_obj is not None:
                pid_obj.value = 1234
            return 1

        with (
            patch("main.verify_system_requirements", return_value=True),
            patch("vgamepad.VX360Gamepad"),
            patch("main.InputHookManager") as mock_hooks,
            patch("main.HighResTimer"),
            patch("main.get_profiles_dir", return_value=Path("profiles")),
            patch.object(sys, "platform", "win32"),
            patch("main.check_xinput_slot_occupied", return_value=False),
            patch("main.replug_controller") as mock_replug,
            patch("main.get_process_image_name", return_value="chrome.exe"),
            patch.object(main_mod._user32, "GetForegroundWindow", return_value=1234),
            patch.object(main_mod._user32, "GetWindowThreadProcessId", side_effect=set_pid),
        ):
            mock_replug.return_value = True
            hooks_inst = mock_hooks.return_value
            hooks_inst.active = False
            hooks_inst.is_healthy = True
            hooks_inst.consume_wake_pulse.return_value = False

            sleep_count = 0

            def fake_sleep(sec: float) -> None:
                nonlocal sleep_count
                sleep_count += 1
                if sleep_count > 2:
                    raise KeyboardInterrupt

            real_lc = main_mod.AppLifecycle()
            real_lc.led_number = 1  # Assigned to Slot 1 (Slot 0 was occupied)
            real_lc.slot_warned = True

            with (
                patch("time.sleep", side_effect=fake_sleep),
                patch("time.monotonic", side_effect=[0.0, 0.0, 2.5, 2.6, 5.0, 5.0]),
                patch.object(main_mod, "AppLifecycle", return_value=real_lc),
            ):
                run_mapper(["--profile", "Shooter"])

                # replug_controller should have been called in the inactive loop
                mock_replug.assert_called_once()
