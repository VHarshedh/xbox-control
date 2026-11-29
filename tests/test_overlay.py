"""Unit tests for overlay.py Win32 Status HUD overlay."""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

import overlay
from overlay import (
    MA_NOACTIVATE,
    SW_SHOWNOACTIVATE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    WS_POPUP,
    StatusOverlay,
    _rgb,
)


class TestOverlayConstants:
    """Validate Win32 constants and extended styles match Windows SDK specifications."""

    def test_window_styles(self) -> None:
        assert WS_POPUP == 0x80000000

    def test_extended_styles(self) -> None:
        assert WS_EX_TRANSPARENT == 0x00000020
        assert WS_EX_LAYERED == 0x00080000
        assert WS_EX_TOPMOST == 0x00000008
        assert WS_EX_NOACTIVATE == 0x08000000
        assert WS_EX_TOOLWINDOW == 0x00000080

    def test_show_and_mouse_activate_constants(self) -> None:
        assert SW_SHOWNOACTIVATE == 4
        assert MA_NOACTIVATE == 3

    def test_rgb_helper(self) -> None:
        # Red: 0x000000FF, Green: 0x0000FF00, Blue: 0x00FF0000 (COLORREF is 0x00bbggrr)
        assert _rgb(255, 0, 0) == 0x000000FF
        assert _rgb(0, 255, 0) == 0x0000FF00
        assert _rgb(0, 0, 255) == 0x00FF0000
        assert _rgb(255, 0, 255) == 0x00FF00FF


class TestStatusOverlayDisabled:
    """Validate that when enabled=False, all operations are safe no-ops."""

    def test_init_disabled(self) -> None:
        hud = StatusOverlay(enabled=False)
        assert hud.enabled is False
        assert hud.hwnd is None
        assert hud.is_alive is False

    def test_methods_are_no_ops_when_disabled(self) -> None:
        hud = StatusOverlay(enabled=False)
        hud.update(active=True, clutch=True, profile_name="Custom", mouse_stick="LS")
        assert hud.active is False
        assert hud.clutch is False
        assert hud.profile_name == "Default"
        assert hud.mouse_stick == "RS"
        hud.stop()
        assert hud.is_alive is False

    def test_context_manager_when_disabled(self) -> None:
        with StatusOverlay(enabled=False) as hud:
            assert hud.enabled is False
            hud.update(active=True, clutch=False, profile_name="FPS", mouse_stick="RS")
        assert hud.is_alive is False


class TestStatusOverlayEnabled:
    """Validate lifecycle and thread-safety of active StatusOverlay."""

    def test_lifecycle_and_updates(self) -> None:
        hud = StatusOverlay(enabled=True)
        try:
            assert hud.enabled is True
            assert hud.is_alive is True
            assert hud.hwnd is not None

            # Verify initial defaults
            assert hud.active is False
            assert hud.clutch is False
            assert hud.profile_name == "Default"
            assert hud.mouse_stick == "RS"

            # Update capture state
            hud.update(active=True, clutch=False, profile_name="Halo", mouse_stick="RS")
            assert hud.active is True
            assert hud.clutch is False
            assert hud.profile_name == "Halo"
            assert hud.mouse_stick == "RS"

            # Update clutch and stick
            hud.update(active=True, clutch=True, profile_name="Halo", mouse_stick="LS")
            assert hud.active is True
            assert hud.clutch is True
            assert hud.profile_name == "Halo"
            assert hud.mouse_stick == "LS"

            # Update long profile name (test truncation branch)
            hud.update(
                active=False,
                clutch=False,
                profile_name="VeryLongProfileNameExceeding12Chars",
                mouse_stick="RS",
            )
            assert hud.active is False
            assert hud.profile_name == "VeryLongProfileNameExceeding12Chars"

        finally:
            hud.stop()

        assert hud.is_alive is False
        assert hud.hwnd is None

        # Verify stop is idempotent
        hud.stop()
        assert hud.is_alive is False

    def test_context_manager_stops_cleanly(self) -> None:
        with StatusOverlay(enabled=True) as hud:
            assert hud.is_alive is True
            hud.update(active=True, clutch=False, profile_name="Overwatch", mouse_stick="RS")
            assert hud.active is True
        assert hud.is_alive is False

    def test_concurrent_updates(self) -> None:
        hud = StatusOverlay(enabled=True)
        errors: list[Exception] = []

        def worker(thread_idx: int) -> None:
            try:
                for i in range(25):
                    hud.update(
                        active=bool(i % 2),
                        clutch=bool((i + thread_idx) % 2),
                        profile_name=f"Profile_{thread_idx}",
                        mouse_stick="LS" if i % 2 == 0 else "RS",
                    )
                    time.sleep(0.002)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        hud.stop()
        assert errors == []
        assert hud.is_alive is False


class TestStatusOverlayGracefulDegradation:
    """Validate behavior when Win32 subsystem is unavailable or fails."""

    def test_fallback_when_user32_is_none(self) -> None:
        with patch.object(overlay, "_user32", None):
            hud = StatusOverlay(enabled=True)
            assert hud.enabled is False
            assert hud.hwnd is None
            assert hud.is_alive is False
            hud.update(True, True, "Test", "RS")
            hud.stop()

    def test_fallback_when_window_creation_fails(self) -> None:
        with patch.object(overlay._user32, "CreateWindowExW", return_value=0):
            hud = StatusOverlay(enabled=True)
            assert hud.hwnd is None
            hud.update(True, False, "Test", "RS")
            hud.stop()
            assert hud.is_alive is False
