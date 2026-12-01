"""Main application entry point for the Mouse & Keyboard to Xbox 360 controller mapper.

Integrates ViGEmBus driver verification, low-level Win32 input hooks,
high-precision 250 Hz hybrid timer, profile management, and virtual
gamepad report delivery.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import ctypes
import ctypes.wintypes as wt
import logging
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import vgamepad_compat  # noqa: F401  # isort: skip
import vgamepad as vg

from driver_check import (
    check_architecture,
    check_python_version,
    check_vgamepad_controller,
    check_vigembus_driver_version,
    check_vigembus_service,
    check_windows_os,
    is_admin,
    is_headless_ci,
)
from input_hooks import (
    DEFAULT_TARGET_PROCESSES,
    VK_F8,
    InputHookManager,
    get_process_image_name,
)
from osk_typer import OskNavigator
from overlay import StatusOverlay
from profiles import ProfileManager
from stick_mapper import HighResTimer, _get_system_directory, _track_period_released, _winmm

logger = logging.getLogger("vg_mapper")

# ── Win32 Function Prototypes & Types ────────────────────────────────────

PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(wt.BOOL, wt.DWORD)

_user32: Any = None
try:
    _user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    _user32.ClipCursor.argtypes = [ctypes.c_void_p]
    _user32.ClipCursor.restype = wt.BOOL
except Exception:
    _user32 = None

_kernel32: Any = None
try:
    _kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    _kernel32.SetConsoleCtrlHandler.argtypes = [PHANDLER_ROUTINE, wt.BOOL]
    _kernel32.SetConsoleCtrlHandler.restype = wt.BOOL
except Exception:
    _kernel32 = None

# Reserved MS-DOS/Windows device names (case-insensitive)
_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(0, 10)}
    | {f"LPT{i}" for i in range(0, 10)}
)

MAX_CONSECUTIVE_TICK_ERRORS: int = 50
TICK_ERROR_LOG_INTERVAL_SEC: float = 1.0
WAKEUP_PULSE_TICKS: int = 10
WAKEUP_STICK_VALUE: int = 1
IDLE_WAKE_INTERVAL_SEC: float = 2.0
IDLE_PULSE_DURATION_SEC: float = 0.040
STICK_DEADBAND: int = 32
WHITELISTED_BROWSER_EXES: frozenset[str] = frozenset(
    {"chrome.exe", "msedge.exe", "brave.exe", "xboxpcapp.exe"}
)


# ── CLI & Profile Name Validation ────────────────────────────────────────


def validate_profile_name(name: str) -> tuple[bool, str]:
    """Validate profile name against path traversal, reserved names, and malformed inputs.

    Returns (is_valid, failure_reason).
    """
    if not isinstance(name, str):
        return False, "Profile name must be a string."

    stripped = name.strip()
    if not stripped:
        return False, "Profile name cannot be empty or whitespace."

    if len(stripped) > 64:
        return False, f"Profile name exceeds maximum length of 64 characters (got {len(stripped)})."

    if "\0" in stripped:
        return False, "Profile name contains forbidden null byte."

    if ":" in stripped:
        return False, "Profile name contains forbidden NTFS Alternate Data Stream separator (':')."

    if ".." in stripped or "\\" in stripped or stripped.startswith("/") or stripped.endswith("/"):
        return (
            False,
            "Profile name contains forbidden path separators or traversal components ('..').",
        )

    # Reject path structures like "sub/profile" while permitting display titles with spaced separators (e.g. "RTS / Menu")
    if "/" in stripped and " / " not in stripped:
        return (
            False,
            "Profile name contains forbidden path separators or traversal components ('..').",
        )

    if stripped.endswith("."):
        return False, "Profile name cannot end with a period."

    # Check for reserved Windows device names (e.g. CON, NUL, COM1, CON.json, con.test.json)
    base_stem = stripped.split(".")[0].split(":")[0].strip().upper()
    if base_stem in _RESERVED_DEVICE_NAMES:
        return False, f"Profile name '{stripped}' refers to a reserved Windows device name."

    # Check forbidden characters for Windows filesystem naming
    forbidden_chars = set('<>"\\|?*')
    found_forbidden = forbidden_chars.intersection(stripped)
    if found_forbidden:
        return (
            False,
            f"Profile name contains forbidden characters: {' '.join(sorted(found_forbidden))}",
        )

    return True, ""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for profile selection, listing, and verbosity."""
    parser = argparse.ArgumentParser(
        description="High-performance mouse & keyboard to Xbox 360 virtual controller mapper."
    )
    parser.add_argument(
        "--check",
        "-c",
        action="store_true",
        help="Verify system requirements, driver status, and exit",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Run in headless CI mode (skips physical driver checks if absent)",
    )
    parser.add_argument(
        "--profile",
        "-p",
        type=str,
        default=None,
        help="Initial profile name or filename (default: Shooter)",
    )
    parser.add_argument(
        "--list-profiles",
        "-l",
        action="store_true",
        help="List all available profiles and exit",
    )
    parser.add_argument(
        "--active",
        "-a",
        action="store_true",
        help="Start with input capture enabled immediately (no F8 needed)",
    )
    parser.add_argument(
        "--report-hz",
        type=int,
        choices=[125, 250],
        default=125,
        help="Virtual gamepad report rate in Hz (choices: 125, 250; default: 125 for cloud streaming)",
    )
    parser.add_argument(
        "--no-hud",
        action="store_true",
        help="Disable lightweight on-screen status HUD",
    )
    parser.add_argument(
        "--allow-any-window",
        action="store_true",
        help="Allow input capture on any foreground window (Warning: May trigger anti-cheat bans in PC games)",
    )
    parser.add_argument(
        "--auto-profile",
        action="store_true",
        help="Enable automatic profile switching between Cloud Nav and game profiles based on window title",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable detailed diagnostic logging",
    )
    return parser.parse_args(argv)


# ── Failsafe Lifecycle Management ────────────────────────────────────────


class AppLifecycle:
    """Manages application lifecycle and guarantees failsafe resource teardown.

    Guarantees that under all exit paths (normal completion, SIGINT, SIGTERM,
    Windows console close/logoff/shutdown, or unhandled runtime exceptions):
    1. Virtual Xbox 360 controller is neutralized and released.
    2. Low-level Win32 hooks are unhooked and hook thread is stopped.
    3. Any cursor clipping or confinement is cleared.
    4. WinMM high-resolution timer period (timeEndPeriod) is restored.
    """

    def __init__(self) -> None:
        self.gamepad: vg.VX360Gamepad | None = None
        self.hooks: InputHookManager | None = None
        self.timer: HighResTimer | None = None
        self.timer_entered: bool = False
        self.overlay: StatusOverlay | None = None
        self.shutdown_event = threading.Event()
        self.led_number: int | None = None
        self.slot_warned: bool = False
        self.vigem_callback: Any = None

        self._cleanup_lock = threading.RLock()
        self._cleaned_up: bool = False
        self._console_ctrl_routine: Any = None
        self._orig_excepthook: Any = sys.excepthook
        self._orig_sigint: Any = None
        self._orig_sigterm: Any = None
        self._registered_atexit: bool = False

    def setup_handlers(self) -> None:
        """Register failsafe handlers for console events, signals, excepthook, and atexit."""
        # 1. atexit registration
        atexit.register(self.cleanup)
        self._registered_atexit = True

        # 2. sys.excepthook override
        self._orig_excepthook = sys.excepthook

        def _failsafe_excepthook(
            etype: type[BaseException],
            val: BaseException,
            tb: Any,
        ) -> None:
            self.cleanup()
            self._orig_excepthook(etype, val, tb)

        sys.excepthook = _failsafe_excepthook

        # 3. Windows SetConsoleCtrlHandler
        if _kernel32 is not None:

            def _ctrl_handler(ctrl_type: int) -> int:
                # 0 = CTRL_C_EVENT, 1 = CTRL_BREAK_EVENT
                # 2 = CTRL_CLOSE_EVENT, 5 = CTRL_LOGOFF_EVENT, 6 = CTRL_SHUTDOWN_EVENT
                self.shutdown_event.set()
                if ctrl_type in (2, 5, 6):
                    self.cleanup()
                    return 1
                return 0

            self._console_ctrl_routine = PHANDLER_ROUTINE(_ctrl_handler)
            _kernel32.SetConsoleCtrlHandler(self._console_ctrl_routine, True)

        # 4. Signal Handlers (main thread only)
        if threading.current_thread() is threading.main_thread():
            try:
                self._orig_sigint = signal.getsignal(signal.SIGINT)
                self._orig_sigterm = signal.getsignal(signal.SIGTERM)

                def _sig_handler(signum: int, frame: Any) -> None:
                    self.shutdown_event.set()
                    if signum == signal.SIGINT:
                        raise KeyboardInterrupt
                    self.cleanup()
                    sys.exit(128 + signum)

                signal.signal(signal.SIGINT, _sig_handler)
                signal.signal(signal.SIGTERM, _sig_handler)
            except (ValueError, OSError):
                pass

    def cleanup(self) -> None:
        """Perform thread-safe, idempotent, failsafe teardown of all resources."""
        with self._cleanup_lock:
            if self._cleaned_up:
                return
            self._cleaned_up = True

            logger.debug("Executing failsafe application cleanup...")

            # 1. Stop status overlay HUD
            if self.overlay is not None:
                with contextlib.suppress(Exception):
                    self.overlay.stop()
                self.overlay = None

            # 2. Release cursor clipping / locks
            if _user32 is not None:
                with contextlib.suppress(Exception):
                    _user32.ClipCursor(None)

            # 2. Stop and unhook Win32 hooks
            if self.hooks is not None:
                with contextlib.suppress(Exception):
                    self.hooks.stop()
                self.hooks = None

            # 3. Neutralize and delete virtual Xbox 360 controller
            if self.gamepad is not None:
                if hasattr(self.gamepad, "unregister_notification"):
                    with contextlib.suppress(Exception):
                        self.gamepad.unregister_notification()
                with contextlib.suppress(Exception):
                    self.gamepad.reset()
                    self.gamepad.update()
                with contextlib.suppress(Exception):
                    del self.gamepad
                self.gamepad = None
            self.vigem_callback = None
            self.led_number = None
            self.slot_warned = False

            # 4. Strictly pair WinMM timeEndPeriod(1)
            if self.timer_entered:
                self.timer_entered = False
                with contextlib.suppress(Exception):
                    if _winmm is not None:
                        _winmm.timeEndPeriod(ctypes.c_uint(1))
                        _track_period_released()
                    elif self.timer is not None:
                        self.timer.__exit__(None, None, None)
                if self.timer is not None:
                    self.timer._is_active = False
                    self.timer = None

            # 5. Restore handlers
            if self._console_ctrl_routine is not None and _kernel32 is not None:
                with contextlib.suppress(Exception):
                    _kernel32.SetConsoleCtrlHandler(self._console_ctrl_routine, False)
                self._console_ctrl_routine = None

            if self._registered_atexit:
                with contextlib.suppress(Exception):
                    atexit.unregister(self.cleanup)
                self._registered_atexit = False

            with contextlib.suppress(Exception):
                sys.excepthook = self._orig_excepthook

            if threading.current_thread() is threading.main_thread():
                with contextlib.suppress(Exception):
                    if self._orig_sigint is not None:
                        signal.signal(signal.SIGINT, self._orig_sigint)
                    if self._orig_sigterm is not None:
                        signal.signal(signal.SIGTERM, self._orig_sigterm)

    def __enter__(self) -> AppLifecycle:
        self.setup_handlers()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.cleanup()


_XINPUT_DLL: Any = None
_XINPUT_LOCK = threading.Lock()


def _get_xinput_dll() -> Any:
    global _XINPUT_DLL
    if _XINPUT_DLL is not None:
        return _XINPUT_DLL
    with _XINPUT_LOCK:
        if _XINPUT_DLL is not None:
            return _XINPUT_DLL
        if sys.platform != "win32":
            return None
        for dll_name in ("xinput1_4.dll", "xinput1_3.dll", "xinput9_1_0.dll"):
            try:
                dll = ctypes.WinDLL(dll_name, winmode=0x00000800)
                _XINPUT_DLL = dll
                return _XINPUT_DLL
            except (TypeError, OSError):
                try:
                    sys_dir = _get_system_directory()
                    dll = ctypes.WinDLL(str(sys_dir / dll_name))
                    _XINPUT_DLL = dll
                    return _XINPUT_DLL
                except Exception:
                    continue
    return None


def check_xinput_slot_occupied(user_index: int = 0) -> bool:
    """Check if an XInput controller slot (0-3) is currently occupied (GAM-04)."""
    if sys.platform != "win32":
        return False
    xinput = _get_xinput_dll()
    if not xinput:
        return False
    try:
        class XINPUT_STATE(ctypes.Structure):
            _fields_ = [
                ("dwPacketNumber", wt.DWORD),
                ("Gamepad", ctypes.c_byte * 12),
            ]

        state = XINPUT_STATE()
        xinput.XInputGetState.argtypes = [wt.DWORD, ctypes.c_void_p]
        xinput.XInputGetState.restype = wt.DWORD
        res = xinput.XInputGetState(user_index, ctypes.byref(state))
        return bool(res == 0)  # ERROR_SUCCESS = 0
    except Exception:
        return False


def replug_controller(lifecycle: AppLifecycle, callback: Any = None) -> bool:
    """Safely hot re-plug the virtual Xbox 360 controller (GAM-04)."""
    try:
        old_gamepad = lifecycle.gamepad
        if old_gamepad is not None:
            with contextlib.suppress(Exception):
                old_gamepad.reset()
                old_gamepad.update()
            lifecycle.gamepad = None
            del old_gamepad
        time.sleep(0.050)
        new_gamepad = vg.VX360Gamepad()
        new_gamepad.reset()
        new_gamepad.update()
        lifecycle.gamepad = new_gamepad
        lifecycle.led_number = 0
        if callback and hasattr(new_gamepad, "register_notification"):
            with contextlib.suppress(Exception):
                new_gamepad.register_notification(callback)
                lifecycle.vigem_callback = callback
        return True
    except Exception as exc:
        logger.warning("Hot re-plug failed: %s", exc)
        return False


def get_profiles_dir() -> Path:
    """Resolve profiles directory safely for source, frozen, or package builds (SEC-05)."""
    # 1. PyInstaller frozen bundle
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        p = Path(sys._MEIPASS) / "profiles"
        if p.is_dir():
            return p
    # 2. Executable parent directory
    if getattr(sys, "frozen", False):
        p = Path(sys.executable).parent / "profiles"
        if p.is_dir():
            return p
    # 3. Source directory
    src_p = Path(__file__).resolve().parent / "profiles"
    if src_p.is_dir():
        return src_p
    # 4. importlib.resources fallback
    try:
        import importlib.resources as pkg_resources
        p = Path(str(pkg_resources.files("profiles")))
        if (p / "profiles").is_dir():
            return p / "profiles"
        if p.is_dir() and any(p.glob("*.json")):
            return p
    except Exception:
        pass
    return src_p


# ── System Verification ──────────────────────────────────────────────────


def verify_system_requirements(ci_mode: bool = False, check_controller: bool = True) -> bool:
    """Verify Python, architecture, Windows OS, ViGEmBus kernel driver, and controller creation."""
    checks = [
        ("Python version", check_python_version()),
        ("Architecture", check_architecture()),
        ("Windows OS", check_windows_os()),
        ("ViGEmBus service", check_vigembus_service(ci_mode=ci_mode)),
        ("ViGEmBus driver version", check_vigembus_driver_version(ci_mode=ci_mode)),
    ]
    if check_controller:
        checks.append(("vgamepad controller", check_vgamepad_controller(ci_mode=ci_mode)))

    for label, (ok, detail) in checks:
        if not ok:
            if label == "ViGEmBus driver version" and "outdated (< 1.22.0)" in detail:
                print(f"[WARN] {label}:", file=sys.stderr)
                for line in detail.splitlines():
                    print(f"       {line}", file=sys.stderr)
                logger.warning("%s: %s", label, detail)
                continue
            print(f"[FAIL] {label}:", file=sys.stderr)
            for line in detail.splitlines():
                print(f"       {line}", file=sys.stderr)
            return False

    return True


# ── Main Mapping Engine ──────────────────────────────────────────────────


def run_mapper(argv: list[str] | None = None) -> int:
    """Initialize subsystems and run the fixed 250 Hz input mapping loop."""
    args = parse_args(argv)

    # Configure structured logging
    log_level = logging.DEBUG if args.verbose else logging.WARNING
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # SEC-04: Warn if running with elevated privileges
    if is_admin():
        print(
            "[WARN] Security Warning: Running xbox-control with Administrator privileges.\n"
            "       Elevated input hooks bypass UIPI isolation and can intercept input across\n"
            "       sensitive administrative windows. Running unprivileged is recommended.",
            file=sys.stderr,
        )
        logger.warning(
            "Running with Administrator privileges (UIPI bypass risk). Unprivileged execution recommended."
        )

    # SEC-03: Warn if --allow-any-window is enabled
    if getattr(args, "allow_any_window", False):
        print(
            "[WARN] Security Warning: --allow-any-window specified. Input capture is permitted\n"
            "       on all foreground windows. Exercise extreme caution with local PC anti-cheat titles.",
            file=sys.stderr,
        )
        logger.warning("--allow-any-window enabled: target process allowlist disabled.")

    profiles_dir = get_profiles_dir()

    ci_mode = args.ci or is_headless_ci()

    # Handle --check
    if args.check:
        ok = verify_system_requirements(ci_mode=ci_mode)
        if ok:
            print("[PASS] System requirements and ViGEmBus driver verification succeeded.")
        return 0 if ok else 1

    # Handle --list-profiles
    if args.list_profiles:
        if not profiles_dir.is_dir():
            print(f"[FAIL] Profiles directory does not exist: {profiles_dir}", file=sys.stderr)
            return 1

        print("Available controller profiles:")
        try:
            json_files = sorted(profiles_dir.glob("*.json"))
            if not json_files:
                print("  (No profile files found in profiles directory)")
                return 0

            loaded_count = 0
            for json_path in json_files:
                try:
                    prof = ProfileManager.load_profile(json_path, base_dir=profiles_dir)
                    print(f"  • {prof.name:<15} ({json_path.name})")
                    loaded_count += 1
                except Exception as p_err:
                    print(f"  • [INVALID] {json_path.name}: {p_err}", file=sys.stderr)

            if loaded_count == 0:
                print("[WARNING] No valid profiles could be loaded.", file=sys.stderr)
                return 1
            return 0
        except Exception as exc:
            print(f"[FAIL] Error reading profiles: {exc}", file=sys.stderr)
            return 1

    # Validate requested profile argument if provided
    if args.profile is not None:
        valid_name, reason = validate_profile_name(args.profile)
        if not valid_name:
            print(f"[FAIL] Invalid profile name: {reason}", file=sys.stderr)
            return 1

    print("=" * 60)
    print("  ViGEmBus Mouse & Keyboard Gamepad Mapper")
    print("=" * 60)

    # 1. Subsystem and Driver Validation
    if not verify_system_requirements(ci_mode=ci_mode, check_controller=False):
        print("\nInitialization failed. Resolve the driver/system issue above.", file=sys.stderr)
        return 1

    # 2. Discover and Load Mapping Profiles
    try:
        profile_mgr = ProfileManager(profiles_dir=profiles_dir)
    except Exception as exc:
        print(f"[FAIL] Error loading profiles: {exc}", file=sys.stderr)
        return 1

    if not profile_mgr.profiles:
        print("[FAIL] No valid profiles loaded.", file=sys.stderr)
        return 1

    # Select requested or default profile
    if args.profile is not None:
        target = args.profile.strip().lower()
        matched_idx: int | None = None
        # 1. Exact match (case-insensitive) against name, stem, or filename
        for idx, prof in enumerate(profile_mgr.profiles):
            if (
                prof.name.lower() == target
                or prof.file_path.stem.lower() == target
                or prof.file_path.name.lower() == target
            ):
                matched_idx = idx
                break

        # 2. Normalized alphanumeric match (e.g. "rts" matches "RTS / Menu" or "rts_menu")
        if matched_idx is None:
            norm_target = "".join(c for c in target if c.isalnum())
            if norm_target:
                for idx, prof in enumerate(profile_mgr.profiles):
                    norm_name = "".join(c for c in prof.name.lower() if c.isalnum())
                    norm_stem = "".join(c for c in prof.file_path.stem.lower() if c.isalnum())
                    if (
                        norm_target in (norm_name, norm_stem)
                        or norm_name.startswith(norm_target)
                        or norm_stem.startswith(norm_target)
                    ):
                        matched_idx = idx
                        break

        if matched_idx is None:
            available = ", ".join(p.name for p in profile_mgr.profiles)
            print(
                f"[FAIL] Profile '{args.profile}' not found. Available profiles: {available}",
                file=sys.stderr,
            )
            return 1
        profile_mgr.current_index = matched_idx
    else:
        # Default profile: look for "Shooter", else first available
        for idx, prof in enumerate(profile_mgr.profiles):
            if prof.name.lower() == "shooter" or prof.file_path.stem.lower() == "shooter":
                profile_mgr.current_index = idx
                break
        else:
            profile_mgr.current_index = 0

    with AppLifecycle() as lifecycle:
        user_selected_profile: str = profile_mgr.current_profile.name
        auto_profile_enabled: bool = bool(getattr(args, "auto_profile", False))
        current_context_label: str | None = None
        osk_typer = OskNavigator()
        was_osk_mode: bool = False
        last_osk_epoch: int | None = None
        last_auto_profile_time: float = 0.0

        # 3. Instantiate Virtual Xbox 360 Controller
        try:
            gamepad = vg.VX360Gamepad()
            gamepad.reset()
            gamepad.update()
            lifecycle.gamepad = gamepad
        except Exception as exc:
            print(f"[FAIL] Failed to allocate virtual controller: {exc}", file=sys.stderr)
            return 1

        stick_swap_override: bool = False

        def get_effective_mouse_stick() -> str:
            prof = profile_mgr.current_profile
            eff = (
                ("left" if prof.stick_config.mouse_stick == "right" else "right")
                if stick_swap_override
                else prof.stick_config.mouse_stick
            )
            return "LS" if eff == "left" else "RS"

        def get_current_slot_alert() -> str | None:
            if isinstance(lifecycle.led_number, int) and lifecycle.led_number > 0:
                return f"SLOT {lifecycle.led_number} (NOT P1)"
            return None

        _slot_lock = threading.Lock()

        def _on_vigem_notification(
            client: Any,
            target: Any,
            large_motor: int,
            small_motor: int,
            led_number: int,
            user_data: Any,
        ) -> None:
            with contextlib.suppress(Exception):
                lifecycle.led_number = led_number
                if isinstance(led_number, int) and led_number > 0 and not lifecycle.slot_warned:
                    with _slot_lock:
                        if not lifecycle.slot_warned:
                            lifecycle.slot_warned = True
                            msg = (
                                f"[WARNING] [ALERT] Virtual controller assigned to XInput Slot {led_number} "
                                f"(Player {led_number + 1})!\n"
                                f"        Slot 0 (Player 1) is currently occupied by another device or ghost controller.\n"
                                f"        xbox.com/play requires Player 1. Disconnect conflicting controllers to allow\n"
                                f"        xbox-control to claim Player 1 via automatic hot re-plug."
                            )
                            logger.warning(msg)
                            print(msg, flush=True)
                            if lifecycle.overlay is not None:
                                lifecycle.overlay.update(
                                    active=lifecycle.hooks.active if lifecycle.hooks else False,
                                    clutch=lifecycle.hooks.clutch_active if lifecycle.hooks else False,
                                    profile_name=profile_mgr.current_profile.name,
                                    mouse_stick=get_effective_mouse_stick(),
                                    slot_alert=f"SLOT {led_number} (NOT P1)",
                                    osk_active=bool(lifecycle.hooks.is_osk_mode() is True) if lifecycle.hooks else False,
                                    context_label=current_context_label,
                                )

        if hasattr(gamepad, "register_notification"):
            with contextlib.suppress(Exception):
                gamepad.register_notification(_on_vigem_notification)
                lifecycle.vigem_callback = _on_vigem_notification

        print(f"  [OK] Controller created (Active Profile: {profile_mgr.current_profile.name})")
        print("  Controls:")
        print("    [~]  Hold for Momentary UI Clutch (free mouse to click Chrome popups)")
        print("    [F7] Wake Controller (pulse L3+A to Chrome/Edge without capturing mouse)")
        print("    [F8] Toggle Input Capture ON / OFF")
        print("    [F9] Cycle Profiles (Shooter <-> RTS / Menu)")
        print("    [F10] Swap Mouse Stick (Right Stick <-> Left Stick)")
        print("    [Ctrl+Up/Down] Step Sensitivity Live (+/- 0.005)")
        print("    [Ctrl+C] Clean Exit")
        print("=" * 60)

        # 4. Initialize Low-Level Win32 Hooks
        try:
            target_allowlist = (
                None if getattr(args, "allow_any_window", False) else DEFAULT_TARGET_PROCESSES
            )
            hooks = InputHookManager(
                toggle_key=VK_F8,
                target_process_allowlist=target_allowlist,
                allow_any_window=getattr(args, "allow_any_window", False),
            )
            lifecycle.hooks = hooks
            hooks.start()
        except Exception as exc:
            print(f"[FAIL] Failed to install Win32 input hooks: {exc}", file=sys.stderr)
            return 1

        # 5. Initialize High-Resolution Timer (UI-05 configurable report rate)
        try:
            report_hz = getattr(args, "report_hz", 125)
            timer = HighResTimer(report_hz)
            lifecycle.timer = timer
            timer.__enter__()
            lifecycle.timer_entered = True
        except Exception as exc:
            print(f"[FAIL] Failed to initialize high-resolution timer: {exc}", file=sys.stderr)
            return 1

        # 6. Initialize Status Overlay HUD (UI-07)
        overlay = StatusOverlay(enabled=not getattr(args, "no_hud", False))
        lifecycle.overlay = overlay

        last_controller_state: tuple[int, int, int, int, int, int, int] | None = None
        ticks_since_update = 0

        def _sync_auto_profile(is_active: bool) -> None:
            nonlocal current_context_label
            nonlocal stick_swap_override
            nonlocal last_controller_state
            nonlocal ticks_since_update

            fg_title = hooks.get_foreground_window_title().lower()
            if "xbox cloud gaming" in fg_title and "play " not in fg_title:
                target_ctx: str | None = "Dashboard"
                target_prof_name: str | None = "cloud nav"
            elif "play " in fg_title and "xbox cloud gaming" in fg_title:
                target_ctx = "Game"
                target_prof_name = user_selected_profile
            else:
                target_ctx = None
                target_prof_name = None

            ctx_changed = current_context_label != target_ctx
            current_context_label = target_ctx
            prof_changed = False

            if (
                target_prof_name is not None
                and profile_mgr.current_profile.name.lower() != target_prof_name.lower()
            ):
                for idx, p in enumerate(profile_mgr.profiles):
                    if p.name.lower() == target_prof_name.lower():
                        profile_mgr.current_profile.reset_controls(gamepad)
                        hooks.reset_held_inputs()
                        stick_swap_override = False
                        profile_mgr.current_index = idx
                        gamepad.reset()
                        gamepad.update()
                        last_controller_state = None
                        ticks_since_update = 0
                        prof_changed = True
                        action_verb = "Switched to" if target_ctx == "Dashboard" else "Restored"
                        print(f"[AUTO-PROFILE] {action_verb} {p.name} ({target_ctx})", flush=True)
                        logger.debug("Auto-profile %s %s (%s)", action_verb.lower(), p.name, target_ctx)
                        break

            if prof_changed or ctx_changed:
                overlay.update(
                    active=is_active,
                    clutch=hooks.clutch_active if is_active else False,
                    profile_name=profile_mgr.current_profile.name,
                    mouse_stick=get_effective_mouse_stick(),
                    slot_alert=get_current_slot_alert(),
                    osk_active=bool(hooks.is_osk_mode() is True),
                    context_label=current_context_label,
                )

        def _reset_osk_session(*, update_hud: bool) -> None:
            nonlocal last_controller_state, ticks_since_update
            osk_typer.reset(gamepad=gamepad)
            profile_mgr.current_profile.reset_controls(gamepad)
            profile_mgr.current_profile.mapper.reset()
            hooks.reset_held_inputs()
            gamepad.reset()
            gamepad.update()
            last_controller_state = None
            ticks_since_update = 0
            if update_hud:
                overlay.update(
                    active=True,
                    clutch=False,
                    profile_name=profile_mgr.current_profile.name,
                    mouse_stick=get_effective_mouse_stick(),
                    slot_alert=get_current_slot_alert(),
                    osk_active=False,
                    context_label=current_context_label,
                )

        # UI-01 Integration: when --active is set, initialize cursor centering, clipping, and target hwnd/pid
        if getattr(args, "active", False):
            if hasattr(hooks, "activate") and callable(hooks.activate):
                hooks.activate()
            else:
                with hooks._lock:
                    hooks._active = True

        was_active = False
        consecutive_tick_errors = 0
        last_tick_error_log = 0.0
        active_ticks = 0
        wakeup_ticks_remaining: int = 0
        wakeup_button_held: bool = False
        wakeup_has_a: bool = False
        last_idle_wake_time: float = time.monotonic()
        prev_fg_exe: str = ""
        clutch_engaged: bool = False
        clutch_ticks: int = 0
        idle_pulse_active: bool = False
        idle_pulse_end_time: float = 0.0
        idle_pulse_has_a: bool = False
        last_slot_check: float = 0.0

        overlay.update(
            active=bool(getattr(args, "active", False)),
            clutch=False,
            profile_name=profile_mgr.current_profile.name,
            mouse_stick=get_effective_mouse_stick(),
            slot_alert=get_current_slot_alert(),
            osk_active=bool(hooks.is_osk_mode() is True),
            context_label=current_context_label,
        )

        try:
            while not lifecycle.shutdown_event.is_set():
                hooks.process_pending_actions()
                if not hooks.is_healthy:
                    hooks.check_hook_health()
                    logger.error(
                        "Low-level Win32 hook subsystem terminated unexpectedly. Shutting down."
                    )
                    return 1

                # ── Profile cycling hotkey check (F9 consumed from hook thread) ──
                if hooks.consume_profile_cycle() is True:
                    try:
                        wakeup_ticks_remaining = 0
                        if wakeup_button_held:
                            if not profile_mgr.current_profile.is_button_active(
                                vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB
                            ):
                                gamepad.release_button(
                                    button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB
                                )
                            if wakeup_has_a and not profile_mgr.current_profile.is_button_active(
                                vg.XUSB_BUTTON.XUSB_GAMEPAD_A
                            ):
                                gamepad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                            wakeup_button_held = False
                        wakeup_has_a = False
                        profile_mgr.current_profile.reset_controls(gamepad)
                        hooks.reset_held_inputs()
                        stick_swap_override = False
                        active_prof = profile_mgr.cycle()
                        if active_prof.name.lower() != "cloud nav":
                            user_selected_profile = active_prof.name
                        gamepad.reset()
                        gamepad.update()
                        last_controller_state = None
                        ticks_since_update = 0
                        print(f"[PROFILE] {active_prof.name}", flush=True)
                        logger.debug("Switched profile to: %s", active_prof.name)
                        overlay.update(
                            active=was_active,
                            clutch=hooks.clutch_active,
                            profile_name=active_prof.name,
                            mouse_stick=get_effective_mouse_stick(),
                            slot_alert=get_current_slot_alert(),
                            osk_active=bool(hooks.is_osk_mode() is True),
                            context_label=current_context_label,
                        )
                    except Exception as cyc_exc:
                        logger.warning("Error cycling profile: %s", cyc_exc)

                # ── Stick swap hotkey check (F10 consumed from hook thread) ──
                if hooks.consume_stick_swap() is True:
                    try:
                        stick_swap_override = not stick_swap_override
                        prof = profile_mgr.current_profile
                        prof.mapper.reset()
                        hooks.consume_mouse_delta()
                        effective_mouse_stick = (
                            ("left" if prof.stick_config.mouse_stick == "right" else "right")
                            if stick_swap_override
                            else prof.stick_config.mouse_stick
                        )
                        gamepad.left_joystick(x_value=0, y_value=0)
                        gamepad.right_joystick(x_value=0, y_value=0)
                        gamepad.update()
                        last_controller_state = None
                        ticks_since_update = 0
                        if effective_mouse_stick == "left":
                            print("[STICK] Mouse -> Left Stick (LS)", flush=True)
                        else:
                            print("[STICK] Mouse -> Right Stick (RS)", flush=True)
                        logger.debug(
                            "Toggled stick swap: effective_mouse_stick=%s", effective_mouse_stick
                        )
                        overlay.update(
                            active=was_active,
                            clutch=hooks.clutch_active,
                            profile_name=prof.name,
                            mouse_stick=get_effective_mouse_stick(),
                            slot_alert=get_current_slot_alert(),
                            osk_active=bool(hooks.is_osk_mode() is True),
                            context_label=current_context_label,
                        )
                    except Exception as swap_exc:
                        logger.warning("Error swapping sticks: %s", swap_exc)

                blocked_proc = (
                    hooks.consume_blocked_process()
                    if hasattr(hooks, "consume_blocked_process")
                    else None
                )
                if isinstance(blocked_proc, str) and blocked_proc:
                    print(
                        f"[BLOCKED] F8 refused for '{blocked_proc}' (not in target allowlist; restart with --allow-any-window)",
                        flush=True,
                    )

                active = hooks.active

                # ── State transition detection ──
                if active != was_active:
                    try:
                        if active:
                            if idle_pulse_active:
                                with contextlib.suppress(Exception):
                                    gamepad.release_button(
                                        button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB
                                    )
                                    if idle_pulse_has_a:
                                        gamepad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                                    gamepad.update()
                                idle_pulse_active = False
                                idle_pulse_has_a = False
                            timer.reset()
                            profile_mgr.current_profile.mapper.reset()
                            wakeup_ticks_remaining = WAKEUP_PULSE_TICKS
                            wakeup_button_held = False
                            wakeup_has_a = False
                            last_controller_state = None
                            ticks_since_update = 0
                            active_ticks = 0
                            print(f"[ON] Profile: {profile_mgr.current_profile.name}", flush=True)
                            logger.debug("Capture activated.")
                            overlay.update(
                                active=True,
                                clutch=False,
                                profile_name=profile_mgr.current_profile.name,
                                mouse_stick=get_effective_mouse_stick(),
                                slot_alert=get_current_slot_alert(),
                                osk_active=bool(hooks.is_osk_mode() is True),
                                context_label=current_context_label,
                            )
                        else:
                            wakeup_ticks_remaining = 0
                            if wakeup_button_held:
                                if not profile_mgr.current_profile.is_button_active(
                                    vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB
                                ):
                                    gamepad.release_button(
                                        button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB
                                    )
                                if wakeup_has_a and not profile_mgr.current_profile.is_button_active(
                                    vg.XUSB_BUTTON.XUSB_GAMEPAD_A
                                ):
                                    gamepad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                                wakeup_button_held = False
                            wakeup_has_a = False
                            profile_mgr.current_profile.reset_controls(gamepad)
                            gamepad.reset()
                            gamepad.update()
                            last_controller_state = None
                            ticks_since_update = 0
                            active_ticks = 0
                            clutch_engaged = False
                            clutch_ticks = 0
                            idle_pulse_active = False
                            idle_pulse_has_a = False
                            was_osk_mode = False
                            last_osk_epoch = None
                            osk_typer.reset(gamepad=gamepad)
                            last_idle_wake_time = time.monotonic()
                            print("[OFF] Mouse/KB Released", flush=True)
                            logger.debug("Capture deactivated.")
                            overlay.update(
                                active=False,
                                clutch=False,
                                profile_name=profile_mgr.current_profile.name,
                                mouse_stick=get_effective_mouse_stick(),
                                slot_alert=get_current_slot_alert(),
                                osk_active=bool(hooks.is_osk_mode() is True),
                                context_label=current_context_label,
                            )
                    except Exception as trans_exc:
                        logger.warning("Error during state transition: %s", trans_exc)
                    was_active = active

                # ── Active controller wakeup hotkey check (F7; inactive path handles its own F7) ──
                if active and hooks.consume_wake_pulse() is True:
                    try:
                        wakeup_ticks_remaining = WAKEUP_PULSE_TICKS
                        wakeup_has_a = True
                        gamepad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB)
                        gamepad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                        gamepad.update()
                        wakeup_button_held = True
                        print("[WAKE] Controller wakeup pulse sent (L3 + A)", flush=True)
                        logger.debug("Manual F7 controller wakeup pulse triggered.")
                    except Exception as wake_exc:
                        logger.warning("Error triggering manual wakeup pulse: %s", wake_exc)

                # ── Inactive idle path: save CPU cycles but keep controller alive in browser ──
                if not active:
                    now = time.monotonic()

                    # Auto-profile check while inactive
                    if auto_profile_enabled and (now - last_auto_profile_time >= 2.0):
                        last_auto_profile_time = now
                        _sync_auto_profile(is_active=False)

                    # GAM-04: Check if Slot 0 becomes free while inactive and hot re-plug
                    if (
                        isinstance(lifecycle.led_number, int)
                        and lifecycle.led_number > 0
                        and (now - last_slot_check >= 1.0)
                    ):
                        last_slot_check = now
                        if not check_xinput_slot_occupied(0) and replug_controller(
                            lifecycle, _on_vigem_notification
                        ):
                            gamepad = lifecycle.gamepad
                            lifecycle.led_number = 0
                            lifecycle.slot_warned = False
                            print(
                                "[REPLUG] Slot 0 detected free — successfully hot re-plugged into Player 1!",
                                flush=True,
                            )
                            logger.info("Hot re-plugged controller into Slot 0.")
                            overlay.update(
                                active=False,
                                clutch=False,
                                profile_name=profile_mgr.current_profile.name,
                                mouse_stick=get_effective_mouse_stick(),
                                slot_alert=None,
                                osk_active=bool(hooks.is_osk_mode() is True),
                                context_label=current_context_label,
                            )

                    # Check if an ongoing non-blocking idle pulse has finished (40 ms duration)
                    if idle_pulse_active:
                        if now >= idle_pulse_end_time:
                            with contextlib.suppress(Exception):
                                gamepad.release_button(
                                    button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB
                                )
                                if idle_pulse_has_a:
                                    gamepad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                                gamepad.update()
                            idle_pulse_active = False
                            idle_pulse_has_a = False
                            last_idle_wake_time = now
                        time.sleep(0.010)
                        continue

                    # Query foreground window
                    cur_hwnd = int(_user32.GetForegroundWindow() or 0) if _user32 else 0
                    cur_pid = wt.DWORD(0)
                    if cur_hwnd != 0 and _user32:
                        with contextlib.suppress(Exception):
                            _user32.GetWindowThreadProcessId(
                                wt.HWND(cur_hwnd), ctypes.byref(cur_pid)
                            )
                    cur_fg_exe = get_process_image_name(cur_pid.value) if cur_pid.value != 0 else ""
                    browser_focused = cur_fg_exe.lower() in WHITELISTED_BROWSER_EXES
                    hooks.refresh_foreground_cache(is_browser=browser_focused, is_allowed=True)
                    browser_just_gained_focus = browser_focused and (
                        cur_fg_exe.lower() != prev_fg_exe.lower()
                    )
                    prev_fg_exe = cur_fg_exe

                    wake_requested = hooks.consume_wake_pulse() is True
                    # Periodic idle keep-alive strictly restricted to whitelisted browser/Xbox foreground windows
                    should_wake = (
                        wake_requested
                        or browser_just_gained_focus
                        or (
                            browser_focused
                            and (now - last_idle_wake_time >= IDLE_WAKE_INTERVAL_SEC)
                        )
                    )

                    if should_wake:
                        try:
                            gamepad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB)
                            if wake_requested:
                                gamepad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                                idle_pulse_has_a = True
                            else:
                                idle_pulse_has_a = False
                            gamepad.update()
                            idle_pulse_active = True
                            idle_pulse_end_time = now + IDLE_PULSE_DURATION_SEC
                            last_idle_wake_time = now

                            if wake_requested:
                                print(
                                    "[WAKE] Controller wakeup pulse sent to browser (A + L3)",
                                    flush=True,
                                )
                                logger.debug("Explicit F7 controller wakeup pulse sent.")
                            elif browser_just_gained_focus:
                                print(
                                    f"[BROWSER] Focus on {cur_fg_exe} detected — auto-pulsed controller wakeup (L3)",
                                    flush=True,
                                )
                        except Exception as idle_wake_exc:
                            logger.warning("Error during idle controller wakeup: %s", idle_wake_exc)
                            idle_pulse_active = False
                            idle_pulse_has_a = False

                    time.sleep(0.010)
                    continue

                # ── Active 250 Hz tick (4 ms budget) ──
                try:
                    dt = timer.wait()
                    if hooks.clutch_active is True:
                        if not clutch_engaged:
                            profile_mgr.current_profile.reset_controls(gamepad)
                            gamepad.reset()
                            gamepad.update()
                            last_controller_state = None
                            ticks_since_update = 0
                            clutch_engaged = True
                            clutch_ticks = 0
                            overlay.update(
                                active=True,
                                clutch=True,
                                profile_name=profile_mgr.current_profile.name,
                                mouse_stick=get_effective_mouse_stick(),
                                slot_alert=get_current_slot_alert(),
                                osk_active=bool(hooks.is_osk_mode() is True),
                                context_label=current_context_label,
                            )
                        clutch_ticks += 1
                        if clutch_ticks % max(1, report_hz // 5) == 0:
                            hooks.refresh_foreground_cache()
                        continue
                    if clutch_engaged:
                        clutch_engaged = False
                        clutch_ticks = 0
                        overlay.update(
                            active=True,
                            clutch=False,
                            profile_name=profile_mgr.current_profile.name,
                            mouse_stick=get_effective_mouse_stick(),
                            slot_alert=get_current_slot_alert(),
                            osk_active=bool(hooks.is_osk_mode() is True),
                            context_label=current_context_label,
                        )

                    active_ticks += 1
                    if active_ticks % max(1, report_hz // 5) == 0 and not hooks.check_foreground_window():
                        continue

                    # ── Auto-Profile window title check (every ~2 seconds) ──
                    if auto_profile_enabled and (
                        active_ticks == 1 or active_ticks % (report_hz * 2) == 0
                    ):
                        _sync_auto_profile(is_active=True)

                    # ── OSK Typer Mode handling ──
                    if hooks.is_osk_mode() is True:
                        raw_epoch = getattr(hooks, "osk_epoch", None)
                        cur_epoch = raw_epoch if isinstance(raw_epoch, int) else None
                        if not was_osk_mode or (
                            cur_epoch is not None and cur_epoch != last_osk_epoch
                        ):
                            was_osk_mode = True
                            last_osk_epoch = cur_epoch
                            _reset_osk_session(update_hud=False)

                        for osk_char in hooks.consume_osk_keys():
                            osk_typer.enqueue_key(osk_char)

                        osk_typer.step(gamepad, dt)

                        if osk_typer.has_submitted():
                            hooks.set_osk_mode(False)
                            was_osk_mode = False
                            _reset_osk_session(update_hud=False)

                        overlay.update(
                            active=True,
                            clutch=False,
                            profile_name=profile_mgr.current_profile.name,
                            mouse_stick=get_effective_mouse_stick(),
                            slot_alert=get_current_slot_alert(),
                            osk_active=bool(hooks.is_osk_mode() is True),
                            context_label=current_context_label,
                        )
                        continue
                    elif was_osk_mode:
                        was_osk_mode = False
                        _reset_osk_session(update_hud=True)

                    prof = profile_mgr.current_profile

                    # ── Live sensitivity hotkey check (Ctrl+Up / Ctrl+Down) (GAM-02) ──
                    sens_step = (
                        hooks.consume_sensitivity_step()
                        if hasattr(hooks, "consume_sensitivity_step")
                        else 0
                    )
                    if isinstance(sens_step, int) and sens_step != 0:
                        new_sens = prof.adjust_sensitivity(sens_step * 0.005)
                        print(f"[SENS] Live sensitivity adjusted: {new_sens:.3f}", flush=True)
                        logger.debug("Live sensitivity adjusted to: %s", new_sens)

                    # Read all inputs
                    dx, dy = hooks.consume_mouse_delta()
                    keys_pressed = hooks.get_keys_pressed()
                    lb, rb, mb, x1, x2 = hooks.get_mouse_buttons()
                    wheel_delta = hooks.consume_wheel_delta()

                    # Cancel wakeup pulse on mouse or key activity
                    if (
                        dx != 0
                        or dy != 0
                        or keys_pressed
                        or lb
                        or rb
                        or mb
                        or x1
                        or x2
                        or wheel_delta != 0
                    ):
                        wakeup_ticks_remaining = 0

                    wakeup_pulse_active = False
                    stick_mx, stick_my = prof.mapper.step(dx, dy, dt)
                    if wakeup_ticks_remaining > 0:
                        stick_mx = WAKEUP_STICK_VALUE
                        stick_my = 0
                        wakeup_pulse_active = True
                        wakeup_ticks_remaining -= 1

                    # B. WASD stick output with diagonal normalization
                    stick_wx, stick_wy = prof.compute_left_stick(keys_pressed)

                    # Determine effective mouse stick (accounting for F10 stick swap override)
                    effective_mouse_stick = (
                        ("left" if prof.stick_config.mouse_stick == "right" else "right")
                        if stick_swap_override
                        else prof.stick_config.mouse_stick
                    )

                    # C. Route mouse and WASD outputs to joysticks based on effective mouse stick
                    if stick_swap_override:
                        # Runtime F10 stick swap: swap mouse and WASD sticks cleanly (no twitch jumping)
                        if prof.stick_config.mouse_stick == "right":
                            lx, ly = stick_mx, stick_my
                            rx, ry = stick_wx, stick_wy
                        else:
                            rx, ry = stick_mx, stick_my
                            lx, ly = stick_wx, stick_wy
                        gamepad.left_joystick(x_value=lx, y_value=ly)
                        gamepad.right_joystick(x_value=rx, y_value=ry)
                    elif effective_mouse_stick == "left":
                        if getattr(prof.stick_config, "rts_camera_pan", False):
                            if stick_mx == 0 and stick_my == 0:
                                lx = max(-32768, min(32767, stick_mx + stick_wx))
                                ly = max(-32768, min(32767, stick_my + stick_wy))
                                rx, ry = 0, 0
                            else:
                                lx, ly = stick_mx, stick_my
                                rx, ry = stick_wx, stick_wy
                        else:
                            # GAM-01: Cleanly blend mouse + WASD on Left Stick clamped to [-32768, 32767], Right Stick neutral
                            lx = max(-32768, min(32767, stick_mx + stick_wx))
                            ly = max(-32768, min(32767, stick_my + stick_wy))
                            rx, ry = 0, 0
                        gamepad.left_joystick(x_value=lx, y_value=ly)
                        gamepad.right_joystick(x_value=rx, y_value=ry)
                    else:
                        gamepad.right_joystick(x_value=stick_mx, y_value=stick_my)
                        gamepad.left_joystick(x_value=stick_wx, y_value=stick_wy)
                        rx, ry = stick_mx, stick_my
                        lx, ly = stick_wx, stick_wy

                    # D. Buttons & Triggers: apply active profile mappings
                    prof.apply_buttons(
                        gamepad=gamepad,
                        keys_pressed=keys_pressed,
                        lbutton=lb,
                        rbutton=rb,
                        mbutton=mb,
                        xbutton1=x1,
                        xbutton2=x2,
                        wheel_delta=wheel_delta,
                        report_hz=report_hz,
                    )

                    # Chromium GamepadProvider button user-gesture wakeup (L3 on F8, L3+A on F7)
                    if wakeup_pulse_active:
                        gamepad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB)
                        if wakeup_has_a:
                            gamepad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                        wakeup_button_held = True
                    elif wakeup_button_held:
                        if not prof.is_button_active(vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB):
                            gamepad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB)
                        if not prof.is_button_active(vg.XUSB_BUTTON.XUSB_GAMEPAD_A):
                            gamepad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
                        wakeup_button_held = False
                        wakeup_has_a = False

                    # E. Commit report to ViGEmBus if state changed or heartbeat reached
                    rep = getattr(gamepad, "report", None)
                    if rep is not None and isinstance(getattr(rep, "sThumbRX", None), (int, float)):
                        current_state = (
                            int(rep.sThumbRX),
                            int(rep.sThumbRY),
                            int(rep.sThumbLX),
                            int(rep.sThumbLY),
                            int(getattr(rep, "bLeftTrigger", 0)),
                            int(getattr(rep, "bRightTrigger", 0)),
                            int(getattr(rep, "wButtons", 0)),
                        )
                    else:
                        btns = hash(
                            frozenset(
                                prof._active_buttons
                                | (
                                    {vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB}
                                    if wakeup_button_held
                                    else set()
                                )
                            )
                        )
                        current_state = (int(rx), int(ry), int(lx), int(ly), 0, 0, btns)

                    ticks_since_update += 1
                    state_changed = False
                    if last_controller_state is None:
                        state_changed = True
                    else:
                        # Digital buttons and triggers: exact match required
                        if (
                            current_state[4] != last_controller_state[4]  # bLeftTrigger
                            or current_state[5] != last_controller_state[5]  # bRightTrigger
                            or current_state[6] != last_controller_state[6]  # wButtons
                        ):
                            state_changed = True
                        else:
                            # Stick axes: always transmit exact (0, 0) transitions immediately;
                            # otherwise suppress changes below STICK_DEADBAND (< 32 units)
                            right_centered = (
                                current_state[0] == 0
                                and current_state[1] == 0
                                and (
                                    last_controller_state[0] != 0
                                    or last_controller_state[1] != 0
                                )
                            )
                            left_centered = (
                                current_state[2] == 0
                                and current_state[3] == 0
                                and (
                                    last_controller_state[2] != 0
                                    or last_controller_state[3] != 0
                                )
                            )
                            if (
                                right_centered
                                or left_centered
                                or abs(current_state[0] - last_controller_state[0])
                                >= STICK_DEADBAND
                                or abs(current_state[1] - last_controller_state[1])
                                >= STICK_DEADBAND
                                or abs(current_state[2] - last_controller_state[2])
                                >= STICK_DEADBAND
                                or abs(current_state[3] - last_controller_state[3])
                                >= STICK_DEADBAND
                            ):
                                state_changed = True

                    if state_changed or ticks_since_update >= 25:
                        gamepad.update()
                        last_controller_state = current_state
                        ticks_since_update = 0

                    consecutive_tick_errors = 0

                except Exception as tick_exc:
                    consecutive_tick_errors += 1
                    last_controller_state = None
                    ticks_since_update = 0

                    # Issue 2: ViGEmBus Hot-Reconnect on Sleep/Wake
                    if consecutive_tick_errors == 10:
                        try:
                            logger.info(
                                "Attempting ViGEmBus controller hot-reconnect at 10 consecutive tick errors."
                            )
                            # Release old controller first so XInput Slot 0 is freed
                            old_pad = lifecycle.gamepad or gamepad
                            if old_pad is not None:
                                if hasattr(old_pad, "unregister_notification"):
                                    with contextlib.suppress(Exception):
                                        old_pad.unregister_notification()
                                with contextlib.suppress(Exception):
                                    old_pad.reset()
                                    old_pad.update()
                            lifecycle.gamepad = None
                            gamepad = None
                            del old_pad

                            new_pad = vg.VX360Gamepad()
                            new_pad.reset()
                            new_pad.update()
                            lifecycle.led_number = 0
                            lifecycle.slot_warned = False
                            if hasattr(new_pad, "register_notification"):
                                with contextlib.suppress(Exception):
                                    new_pad.register_notification(_on_vigem_notification)
                            gamepad = new_pad
                            lifecycle.gamepad = gamepad
                            last_controller_state = None
                        except Exception as reconnect_exc:
                            logger.warning("Hot-reconnect attempt failed: %s", reconnect_exc)

                    # Failsafe: reset controller immediately to prevent stuck inputs
                    if gamepad is not None:
                        with contextlib.suppress(Exception):
                            gamepad.reset()
                            gamepad.update()

                    # Throttle logging to prevent fast-path I/O saturation (at most 1 log / sec)
                    now = time.monotonic()
                    if now - last_tick_error_log >= TICK_ERROR_LOG_INTERVAL_SEC:
                        logger.warning(
                            "Transient per-tick error in mapping loop: %s (consecutive: %d)",
                            tick_exc,
                            consecutive_tick_errors,
                        )
                        last_tick_error_log = now

                    # Break out safely if persistent failure occurs (e.g. driver lost)
                    if consecutive_tick_errors >= MAX_CONSECUTIVE_TICK_ERRORS:
                        logger.error(
                            "Fatal: %d consecutive tick errors in 250 Hz loop. Shutting down.",
                            MAX_CONSECUTIVE_TICK_ERRORS,
                        )
                        if _user32 is not None:
                            with contextlib.suppress(Exception):
                                _user32.ClipCursor(None)
                        with contextlib.suppress(Exception):
                            hooks.stop()
                        return 1

        except KeyboardInterrupt:
            print("\nShutdown requested by user (Ctrl+C).")
        except Exception as loop_exc:
            logger.error("Unhandled runtime exception in mapping loop: %s", loop_exc, exc_info=True)
            return 1
        finally:
            with contextlib.suppress(Exception):
                overlay.stop()
            print("Releasing virtual controller and Win32 hooks...")

    print("Shutdown complete.")
    return 0


def main() -> None:
    """CLI entry point for xbox-control console script (SEC-05)."""
    sys.exit(run_mapper())


if __name__ == "__main__":
    main()
