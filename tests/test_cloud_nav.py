"""Unit tests for Cloud Nav profile validation and behavior."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import vgamepad_compat  # noqa: F401  # isort: skip
import vgamepad as vg

from profiles import Profile, ProfileManager


@pytest.fixture
def cloud_nav_path() -> Path:
    return Path(__file__).resolve().parent.parent / "profiles" / "cloud_nav.json"


class TestCloudNavProfile:
    """Validate schema, parameters, and controller actions of Cloud Nav profile."""

    def test_file_exists(self, cloud_nav_path: Path) -> None:
        assert cloud_nav_path.is_file(), f"Profile not found at {cloud_nav_path}"

    def test_json_validity(self, cloud_nav_path: Path) -> None:
        with open(cloud_nav_path, encoding="utf-8") as f:
            data = json.load(f)

        assert data["name"] == "Cloud Nav"
        assert "stick_config" in data
        assert "wasd_left_stick" in data
        assert "buttons" in data

    def test_load_profile(self, cloud_nav_path: Path) -> None:
        prof = ProfileManager.load_profile(cloud_nav_path)
        assert isinstance(prof, Profile)
        assert prof.name == "Cloud Nav"

        cfg = prof.stick_config
        assert cfg.sensitivity == pytest.approx(0.050)
        assert cfg.curve_exponent == pytest.approx(1.0)
        assert cfg.deadzone_comp == pytest.approx(0.10)
        assert cfg.decay_rate == pytest.approx(0.60)
        assert cfg.smoothing_alpha == pytest.approx(0.65)
        assert cfg.invert_y is False
        assert cfg.mouse_stick == "left"
        assert cfg.rts_camera_pan is False

    def test_wasd_config(self, cloud_nav_path: Path) -> None:
        prof = ProfileManager.load_profile(cloud_nav_path)
        assert prof.wasd.up == 87     # W
        assert prof.wasd.down == 83   # S
        assert prof.wasd.left == 65   # A
        assert prof.wasd.right == 68  # D

    def test_buttons_mapping(self, cloud_nav_path: Path) -> None:
        prof = ProfileManager.load_profile(cloud_nav_path)
        mock_gamepad = MagicMock()

        # Test MOUSE_LEFT -> A
        prof.apply_buttons(mock_gamepad, set(), lbutton=True, rbutton=False, mbutton=False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)

        mock_gamepad.reset_mock()
        # Test MOUSE_RIGHT -> B
        prof.apply_buttons(mock_gamepad, set(), lbutton=False, rbutton=True, mbutton=False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_B)

        mock_gamepad.reset_mock()
        # Test VK_RETURN (13) -> A
        prof.apply_buttons(mock_gamepad, {0x0D}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)

        mock_gamepad.reset_mock()
        # Test VK_ESCAPE (27) -> B
        prof.apply_buttons(mock_gamepad, {0x1B}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_B)

        mock_gamepad.reset_mock()
        # Test VK_BACK (8) -> B
        prof.apply_buttons(mock_gamepad, {0x08}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_B)

        mock_gamepad.reset_mock()
        # Test VK_SPACE (32) -> A
        prof.apply_buttons(mock_gamepad, {0x20}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)

        mock_gamepad.reset_mock()
        # Test VK_UP (38) -> DPAD_UP
        prof.apply_buttons(mock_gamepad, {0x26}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP)

        mock_gamepad.reset_mock()
        # Test VK_DOWN (40) -> DPAD_DOWN
        prof.apply_buttons(mock_gamepad, {0x28}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN)

        mock_gamepad.reset_mock()
        # Test VK_LEFT (37) -> DPAD_LEFT
        prof.apply_buttons(mock_gamepad, {0x25}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT)

        mock_gamepad.reset_mock()
        # Test VK_RIGHT (39) -> DPAD_RIGHT
        prof.apply_buttons(mock_gamepad, {0x27}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT)

        mock_gamepad.reset_mock()
        # Test VK_1 (49) -> DPAD_UP
        prof.apply_buttons(mock_gamepad, {0x31}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP)

        mock_gamepad.reset_mock()
        # Test VK_2 (50) -> DPAD_RIGHT
        prof.apply_buttons(mock_gamepad, {0x32}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT)

        mock_gamepad.reset_mock()
        # Test VK_3 (51) -> DPAD_DOWN
        prof.apply_buttons(mock_gamepad, {0x33}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN)

        mock_gamepad.reset_mock()
        # Test VK_4 (52) -> DPAD_LEFT
        prof.apply_buttons(mock_gamepad, {0x34}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT)

        mock_gamepad.reset_mock()
        # Test WHEEL_UP (> 0) -> DPAD_UP
        prof.apply_buttons(mock_gamepad, set(), False, False, False, wheel_delta=120)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP)

        mock_gamepad.reset_mock()
        # Test WHEEL_DOWN (< 0) -> DPAD_DOWN
        prof.apply_buttons(mock_gamepad, set(), False, False, False, wheel_delta=-120)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN)

        mock_gamepad.reset_mock()
        # Test VK_Q -> LEFT_SHOULDER
        prof.apply_buttons(mock_gamepad, {ord("Q")}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER)

        mock_gamepad.reset_mock()
        # Test VK_E -> RIGHT_SHOULDER
        prof.apply_buttons(mock_gamepad, {ord("E")}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER)

        mock_gamepad.reset_mock()
        # Test VK_X -> X
        prof.apply_buttons(mock_gamepad, {ord("X")}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_X)

        mock_gamepad.reset_mock()
        # Test VK_LSHIFT (160) -> Y
        prof.apply_buttons(mock_gamepad, {0xA0}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)

        mock_gamepad.reset_mock()
        # Test VK_TAB (9) -> BACK
        prof.apply_buttons(mock_gamepad, {0x09}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK)

        mock_gamepad.reset_mock()
        # Test VK_HOME (36) -> GUIDE
        prof.apply_buttons(mock_gamepad, {0x24}, False, False, False)
        mock_gamepad.press_button.assert_any_call(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_GUIDE)

    def test_manager_discovery(self, cloud_nav_path: Path) -> None:
        mgr = ProfileManager(profiles_dir=cloud_nav_path.parent)
        names = [p.name for p in mgr.profiles]
        assert "Cloud Nav" in names
