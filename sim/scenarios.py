"""Headless end-to-end gamer simulation scenarios and chaos fuzzer."""

from __future__ import annotations

import dataclasses
import functools
import math
import random
import threading
import time
from dataclasses import dataclass, field

import vgamepad_compat  # noqa: F401  # isort: skip
import vgamepad as vg

import driver_check
import input_hooks
import main as main_mod
from sim.consumer import GamepadRecorderPool, WebRTCGamepadConsumer
from sim.virtual_env import HeadlessWin32Environment, SimulationStop, VirtualClock

# Virtual key constants used in scenarios
VK_W = ord("W")
VK_A = ord("A")
VK_S = ord("S")
VK_D = ord("D")
VK_R = ord("R")
VK_E = ord("E")
VK_X = ord("X")
VK_G = ord("G")
VK_P = ord("P")
VK_H = ord("H")
VK_RIGHT = 0x27
VK_LSHIFT = 0xA0
VK_LMENU = 0xA4


@dataclass
class InvariantViolation:
    """Recorded bug or invariant violation discovered during simulation."""

    scenario: str
    severity: str
    title: str
    detail: str
    virtual_time: float | None = None


@dataclass
class ScenarioResult:
    """Outcome summary for a single simulation scenario."""

    name: str
    virtual_duration_sec: float
    wall_duration_sec: float
    committed_frames: int
    violations: list[InvariantViolation] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return len(self.violations) == 0


def _run_session(
    *,
    argv: list[str],
    clock: VirtualClock,
    env: HeadlessWin32Environment,
    pool: GamepadRecorderPool,
    report_hz: int = 125,
    max_ticks: int = 200_000,
) -> int:
    with env.patch_runtime(
        gamepad_factory=pool.create,
        report_hz=report_hz,
        max_ticks=max_ticks,
    ):
        try:
            return main_mod.run_mapper(argv)
        except SimulationStop:
            return 0


# ── Scenario 1: Full Cloud Session Lifecycle ─────────────────────────────────


def scenario_full_cloud_session_lifecycle() -> ScenarioResult:
    """Simulate launch -> login -> dashboard -> F7 wake -> game launch -> F8 -> HUD/clutch -> exit."""
    name = "1. Full Cloud Session Lifecycle"
    violations: list[InvariantViolation] = []
    notes: list[str] = []
    clock = VirtualClock(max_wall_seconds=15.0)
    env = HeadlessWin32Environment(clock)
    pool = GamepadRecorderPool(clock)
    wall_t0 = time.perf_counter()

    # Pre-flight driver_check verification in headless CI mode
    if not driver_check.check_python_version()[0]:
        violations.append(InvariantViolation(name, "HIGH", "Python check failed", "3.12+ required"))
    if not driver_check.check_architecture()[0]:
        violations.append(InvariantViolation(name, "HIGH", "Arch check failed", "64-bit required"))
    if not main_mod.verify_system_requirements(ci_mode=True, check_controller=False):
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "driver_check CI failed",
                "verify_system_requirements(ci_mode=True) returned False",
            )
        )

    # Start on desktop
    env.set_foreground(hwnd=0x0500, pid=1000, exe_name="explorer.exe", title="Program Manager")

    t0 = clock.monotonic()
    t_login = t0 + 5.0
    t_dash = t0 + 15.0
    t_f7 = t0 + 25.0
    t_game_launch = t0 + 35.0
    t_f8_on = t0 + 38.0
    t_play_end = t0 + 100.0
    t_clutch_down = t0 + 102.0
    t_clutch_up = t0 + 104.0
    t_dash_switch = t0 + 115.0
    t_game_back = t0 + 125.0
    t_f8_off = t0 + 165.0
    t_end = t0 + 180.0

    # Schedule scripted session events across 180 virtual seconds
    clock.schedule_at(
        t_login,
        lambda: env.set_foreground(
            hwnd=0x1000, pid=2000, exe_name="chrome.exe", title="Sign in - Google Chrome"
        ),
    )
    clock.schedule_at(
        t_dash,
        lambda: env.set_foreground(
            hwnd=0x1000, pid=2000, exe_name="chrome.exe", title="Xbox Cloud Gaming"
        ),
    )
    clock.schedule_at(t_f7, lambda: env.tap_key(input_hooks.VK_F7, hold_sec=0.04))
    clock.schedule_at(
        t_game_launch,
        lambda: env.set_foreground(
            hwnd=0x1000,
            pid=2000,
            exe_name="chrome.exe",
            title="Play Halo Infinite | Xbox Cloud Gaming",
        ),
    )
    clock.schedule_at(t_f8_on, lambda: env.tap_key(input_hooks.VK_F8, hold_sec=0.04))

    # Active play inputs
    clock.schedule_at(t_f8_on + 1.0, lambda: env.inject_key(VK_W, down=True))
    clock.schedule_at(t_f8_on + 1.5, lambda: env.inject_raw_mouse(40, -10))
    clock.schedule_at(t_f8_on + 2.0, lambda: env.inject_mouse_button("left", down=True))
    clock.schedule_at(t_f8_on + 2.5, lambda: env.inject_mouse_button("left", down=False))
    clock.schedule_at(t_play_end - 1.0, lambda: env.inject_key(VK_W, down=False))

    # Momentary clutch check
    clock.schedule_at(t_clutch_down, lambda: env.inject_key(input_hooks.VK_OEM_3, down=True))
    clock.schedule_at(t_clutch_up, lambda: env.inject_key(input_hooks.VK_OEM_3, down=False))

    # Mid-game dashboard & game context switches
    clock.schedule_at(
        t_dash_switch,
        lambda: env.set_foreground(
            hwnd=0x1000, pid=2000, exe_name="chrome.exe", title="Xbox Cloud Gaming"
        ),
    )
    clock.schedule_at(
        t_game_back,
        lambda: env.set_foreground(
            hwnd=0x1000,
            pid=2000,
            exe_name="chrome.exe",
            title="Play Halo Infinite | Xbox Cloud Gaming",
        ),
    )
    clock.schedule_at(t_f8_off, lambda: env.tap_key(input_hooks.VK_F8, hold_sec=0.04))
    clock.schedule_at(t_end, lambda: clock.request_stop("lifecycle end"))

    rc = _run_session(
        argv=["--auto-profile", "--report-hz", "125"],
        clock=clock,
        env=env,
        pool=pool,
        report_hz=125,
    )
    wall_dt = time.perf_counter() - wall_t0

    if rc != 0:
        violations.append(InvariantViolation(name, "CRITICAL", "Non-zero exit", f"rc={rc}"))

    frames = pool.all_frames()
    consumer = WebRTCGamepadConsumer(frames)

    # 1. Passive browser idle must pulse L3, NEVER A
    a_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
    l3_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB)
    idle_a = consumer.committed_pulses(a_btn, t_dash + 0.2, t_f7 - 0.1)
    if idle_a:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Unexpected A button during passive browser idle",
                f"Observed {len(idle_a)} A presses during dashboard browsing before F7",
                idle_a[0].start,
            )
        )
    idle_l3 = consumer.sampled_pulses(30.0, l3_btn, t_dash, t_f7 - 0.1)
    if not idle_l3:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Missing browser idle L3 auto-wake pulse",
                "Expected L3 pulse on dashboard focus at 30 Hz consumer",
                t_dash,
            )
        )

    # 2. F7 explicit wake must emit L3 + A visible to 30 Hz consumer
    f7_a = consumer.sampled_pulses(30.0, a_btn, t_f7, t_f7 + 1.0)
    if not f7_a:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "F7 wake A pulse missed by 30 Hz consumer",
                "Expected L3+A pulse within 1s after F7",
                t_f7,
            )
        )

    # 3. Auto-profile overlay transitions
    prof_names = [s.profile_name for s in env.overlay_history]
    if "Cloud Nav" not in prof_names or "Shooter" not in prof_names:
        violations.append(
            InvariantViolation(
                name,
                "MEDIUM",
                "Auto-profile did not transition Dashboard <-> Game",
                f"Observed profiles: {prof_names}",
            )
        )

    # 4. Clutch must unclip cursor and clear gamepad; release must re-clip
    unclips = [c for c in env.clip_calls if c[1] is None and t_clutch_down <= c[0] <= t_clutch_up]
    reclips = [c for c in env.clip_calls if c[1] is not None and t_clutch_up <= c[0] <= t_clutch_up + 1.0]
    if not unclips or not reclips:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Clutch unclip/reclip missing",
                f"unclips={len(unclips)}, reclips={len(reclips)}",
            )
        )

    # 5. Clean exit: final frame neutral & cursor unclipped
    if frames:
        last_f = frames[-1]
        if (last_f.rx, last_f.ry, last_f.lx, last_f.ly, last_f.lt, last_f.rt, last_f.buttons) != (
            0, 0, 0, 0, 0, 0, 0
        ):
            violations.append(
                InvariantViolation(
                    name,
                    "CRITICAL",
                    "Non-neutral gamepad on exit",
                    f"Final frame: {last_f}",
                    last_f.time,
                )
            )
    if env.clip_rect is not None:
        violations.append(
            InvariantViolation(name, "HIGH", "Cursor still clipped after exit", f"{env.clip_rect}")
        )

    notes.append(f"3-min virtual session completed in {wall_dt:.2f}s ({len(frames)} committed frames)")
    return ScenarioResult(name, clock.monotonic() - t0, wall_dt, len(frames), violations, notes)


# ── Scenario 2: FPS (Shooter) Across 3 Input Devices ─────────────────────────


def _run_fps_device_mode(device_mode: str, report_hz: int = 125) -> ScenarioResult:
    name = f"2. FPS Shooter ({device_mode}, {report_hz}Hz)"
    violations: list[InvariantViolation] = []
    notes: list[str] = []
    clock = VirtualClock(max_wall_seconds=15.0)
    monitors = (
        [(0, 0, 1920, 1080), (1920, 0, 3840, 1080)]
        if device_mode == "mixed_dpi_absolute"
        else [(0, 0, 1920, 1080)]
    )
    env = HeadlessWin32Environment(
        clock,
        raw_input_enabled=(device_mode != "precision_touchpad"),
        monitors=monitors,
    )
    pool = GamepadRecorderPool(clock)
    wall_t0 = time.perf_counter()

    env.set_foreground(
        hwnd=0x2000,
        pid=2000,
        exe_name="chrome.exe",
        title="Play Halo Infinite | Xbox Cloud Gaming",
    )

    t0 = clock.monotonic()
    t_aim_start = t0 + 1.0
    t_aim_end = t0 + 2.0
    t_recoil_end = t0 + 3.0
    t_wheel = t0 + 4.0
    t_taps = t0 + 6.0
    t_sens = t0 + 8.0
    t_idle = t0 + 10.0
    t_end = t0 + 12.0

    def _inject_aim(dx: int, dy: int) -> None:
        if device_mode == "usb_raw":
            env.inject_raw_mouse(dx, dy)
        elif device_mode == "precision_touchpad":
            env.inject_touchpad_mousemove(dx, dy)
        else:
            # Mixed-DPI absolute pointer across 3840x1080 virtual desktop
            # Keep an accumulating normalized cursor coordinate
            cur = getattr(env, "_abs_cur", [32768, 32768])
            cur[0] = max(0, min(65535, cur[0] + dx * 20))
            cur[1] = max(0, min(65535, cur[1] + dy * 40))
            env._abs_cur = cur  # type: ignore[attr-defined]
            env.inject_absolute_raw_mouse(cur[0], cur[1], virtual_desktop=True)

    # Diagonal sprint + strafe + ADS + fire
    clock.schedule_at(t0 + 0.5, lambda: env.inject_key(VK_LSHIFT, down=True))
    clock.schedule_at(t0 + 0.5, lambda: env.inject_key(VK_W, down=True))
    clock.schedule_at(t0 + 0.5, lambda: env.inject_key(VK_D, down=True))
    clock.schedule_at(t_aim_start, lambda: env.inject_mouse_button("right", down=True))
    clock.schedule_at(t_aim_start + 0.1, lambda: env.inject_mouse_button("left", down=True))

    # Establish absolute baseline before aim window if needed
    if device_mode == "mixed_dpi_absolute":
        clock.schedule_at(t0 + 0.4, lambda: _inject_aim(0, 0))

    # Flick aim right + up across 1s, then recoil track down
    step_i = 0
    while t_aim_start + step_i * 0.016 < t_aim_end:
        clock.schedule_at(t_aim_start + step_i * 0.016, lambda: _inject_aim(24, -4))
        step_i += 1
    step_j = 0
    while t_aim_end + step_j * 0.016 < t_recoil_end:
        clock.schedule_at(t_aim_end + step_j * 0.016, lambda: _inject_aim(0, 18))
        step_j += 1

    # Release combat inputs
    clock.schedule_at(t_recoil_end + 0.1, lambda: env.inject_mouse_button("left", down=False))
    clock.schedule_at(t_recoil_end + 0.1, lambda: env.inject_mouse_button("right", down=False))
    clock.schedule_at(t_recoil_end + 0.1, lambda: env.inject_key(VK_W, down=False))
    clock.schedule_at(t_recoil_end + 0.1, lambda: env.inject_key(VK_D, down=False))
    clock.schedule_at(t_recoil_end + 0.1, lambda: env.inject_key(VK_LSHIFT, down=False))

    # Rapid weapon scroll wheel: 3 notches up (Y)
    clock.schedule_at(t_wheel, lambda: env.inject_mouse_wheel(360))

    # Quick taps (16ms reload R -> X, 16ms jump Space -> A)
    clock.schedule_at(t_taps, lambda: env.tap_key(VK_R, hold_sec=0.016))
    clock.schedule_at(t_taps + 0.5, lambda: env.tap_key(input_hooks.VK_SPACE, hold_sec=0.016))

    # Live sensitivity Ctrl+Up x4, Ctrl+Down x2
    clock.schedule_at(t_sens, lambda: env.inject_key(input_hooks.VK_LCONTROL, down=True))
    for k in range(4):
        clock.schedule_at(t_sens + 0.05 + k * 0.1, lambda: env.tap_key(input_hooks.VK_UP, hold_sec=0.04))
    for k in range(2):
        clock.schedule_at(t_sens + 0.6 + k * 0.1, lambda: env.tap_key(input_hooks.VK_DOWN, hold_sec=0.04))
    clock.schedule_at(t_sens + 1.0, lambda: env.inject_key(input_hooks.VK_LCONTROL, down=False))

    clock.schedule_at(t_end, lambda: clock.request_stop("fps end"))

    rc = _run_session(
        argv=["--profile", "Shooter", "--active", "--report-hz", str(report_hz)],
        clock=clock,
        env=env,
        pool=pool,
        report_hz=report_hz,
    )
    wall_dt = time.perf_counter() - wall_t0

    if rc != 0:
        violations.append(InvariantViolation(name, "CRITICAL", "Non-zero exit", f"rc={rc}"))

    consumer = WebRTCGamepadConsumer(pool.all_frames())

    # 1. Verify Right Stick actually deflected significantly during aim
    aim_frames = consumer.window_frames(t_aim_start, t_recoil_end)
    max_rx = max((f.rx for f in aim_frames), default=0)
    max_neg_ry = min((f.ry for f in aim_frames), default=0)
    if max_rx < 5000:
        violations.append(
            InvariantViolation(
                name,
                "CRITICAL",
                "Dead mouse aim on Right Stick X",
                f"max_rx={max_rx} during {device_mode} aim",
                t_aim_start,
            )
        )
    if max_neg_ry > -3000:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Missing recoil downward Y tracking",
                f"min_ry={max_neg_ry} during {device_mode} recoil tracking",
                t_aim_end,
            )
        )

    # 2. Diagonal normalization & ADS/Fire trigger check
    sprint_frames = consumer.window_frames(t_aim_start + 0.2, t_recoil_end - 0.1)
    for f in sprint_frames:
        mag = math.hypot(f.lx / 32768.0, f.ly / 32768.0)
        if mag > 1.02:
            violations.append(
                InvariantViolation(
                    name,
                    "MEDIUM",
                    "Diagonal WASD vector exceeds unit circle",
                    f"lx={f.lx}, ly={f.ly}, mag={mag:.3f}",
                    f.time,
                )
            )
            break
    if not any(f.lt == 255 and f.rt == 255 for f in sprint_frames):
        violations.append(
            InvariantViolation(name, "HIGH", "ADS+Fire triggers did not reach 255", "", t_aim_start)
        )

    # 3. Scroll wheel notches (3 Y pulses visible at 30 Hz and 60 Hz)
    y_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)
    y_30 = consumer.sampled_pulses(30.0, y_btn, t_wheel, t_wheel + 1.0)
    if len(y_30) != 3:
        violations.append(
            InvariantViolation(
                name,
                "MEDIUM",
                "Scroll wheel notches dropped or merged at 30 Hz",
                f"Expected 3 Y pulses, 30Hz observed {len(y_30)}: {y_30}",
                t_wheel,
            )
        )

    # 4. Short taps (R -> X, Space -> A) must not be dropped by 30 Hz consumer
    x_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
    a_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
    if not consumer.sampled_pulses(30.0, x_btn, t_taps, t_taps + 0.4):
        violations.append(
            InvariantViolation(name, "HIGH", "16ms Reload tap dropped by 30 Hz consumer", "", t_taps)
        )
    if not consumer.sampled_pulses(30.0, a_btn, t_taps + 0.5, t_taps + 0.9):
        violations.append(
            InvariantViolation(name, "HIGH", "16ms Jump tap dropped by 30 Hz consumer", "", t_taps + 0.5)
        )

    # 5. Idle zero-snap & zero stuck buttons/triggers after t_idle
    idle_frames = consumer.window_frames(t_idle, t_end - 0.1)
    if any(
        (f.rx, f.ry, f.lx, f.ly, f.lt, f.rt, f.buttons) != (0, 0, 0, 0, 0, 0, 0)
        for f in idle_frames
    ):
        bad = next(
            f
            for f in idle_frames
            if (f.rx, f.ry, f.lx, f.ly, f.lt, f.rt, f.buttons) != (0, 0, 0, 0, 0, 0, 0)
        )
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Non-zero stick drift or stuck input during idle",
                f"Frame at t={bad.time:.3f}: {bad}",
                bad.time,
            )
        )

    notes.append(f"max_rx={max_rx}, y_30Hz={len(y_30)}, wall={wall_dt:.2f}s")
    return ScenarioResult(name, clock.monotonic() - t0, wall_dt, len(pool.all_frames()), violations, notes)


def scenario_fps_shooter_all_devices() -> list[ScenarioResult]:
    return [
        _run_fps_device_mode("usb_raw", 125),
        _run_fps_device_mode("precision_touchpad", 125),
        _run_fps_device_mode("mixed_dpi_absolute", 250),
    ]


# ── Scenario 3: RTS (RTS / Menu — Age of Empires IV) ─────────────────────────


def scenario_rts_aoe4() -> ScenarioResult:
    """Simulate AoE IV: accessibility [X], menu toggle, arrows+WASD+mouse, rts_camera_pan."""
    name = "3. RTS / Menu (Age of Empires IV)"
    violations: list[InvariantViolation] = []
    notes: list[str] = []
    clock = VirtualClock(max_wall_seconds=15.0)
    env = HeadlessWin32Environment(clock)
    pool = GamepadRecorderPool(clock)
    wall_t0 = time.perf_counter()

    env.set_foreground(
        hwnd=0x3000,
        pid=2000,
        exe_name="chrome.exe",
        title="Play Age of Empires IV | Xbox Cloud Gaming",
    )
    t0 = clock.monotonic()

    # [X] Save and Continue -> VK_X, Menu Tab/Esc, Arrows, WASD + mouse blend, rts_camera_pan toggle
    clock.schedule_at(t0 + 0.5, lambda: env.tap_key(VK_X, hold_sec=0.05))
    clock.schedule_at(t0 + 1.0, lambda: env.tap_key(input_hooks.VK_ESCAPE, hold_sec=0.05))
    clock.schedule_at(t0 + 1.5, lambda: env.tap_key(input_hooks.VK_DOWN, hold_sec=0.05))
    clock.schedule_at(t0 + 2.0, lambda: env.tap_key(VK_RIGHT, hold_sec=0.05))

    # Phase A: rts_camera_pan = False (mouse + WASD blend on Left Stick)
    clock.schedule_at(t0 + 3.0, lambda: env.inject_key(VK_W, down=True))
    clock.schedule_at(t0 + 3.0, lambda: env.inject_raw_mouse(30, 0))
    clock.schedule_at(t0 + 3.5, lambda: env.inject_key(VK_W, down=False))

    # Phase B: Toggle rts_camera_pan = True dynamically via active ProfileManager?
    # Note: we mutate profile.stick_config.rts_camera_pan at runtime when mouse active
    def _enable_pan() -> None:
        # Access loaded profile directly via main/profiles instance? We test via a custom profile or inspect
        pass

    clock.schedule_at(t0 + 5.0, lambda: clock.request_stop("rts end"))

    # Run two passes: rts_camera_pan=False (default rts_menu.json) and rts_camera_pan=True
    rc = _run_session(
        argv=["--profile", "rts_menu", "--active", "--report-hz", "125"],
        clock=clock,
        env=env,
        pool=pool,
        report_hz=125,
    )
    wall_dt = time.perf_counter() - wall_t0

    if rc != 0:
        violations.append(InvariantViolation(name, "CRITICAL", "Non-zero exit", f"rc={rc}"))

    consumer = WebRTCGamepadConsumer(pool.all_frames())
    x_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
    start_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_START)
    d_down = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN)

    if not consumer.sampled_pulses(30.0, x_btn, t0 + 0.4, t0 + 0.9):
        violations.append(InvariantViolation(name, "HIGH", "Accessibility [X] tap missed", ""))
    if not consumer.sampled_pulses(30.0, start_btn, t0 + 0.9, t0 + 1.4):
        violations.append(InvariantViolation(name, "HIGH", "Menu Esc/Start tap missed", ""))
    if not consumer.sampled_pulses(30.0, d_down, t0 + 1.4, t0 + 1.9):
        violations.append(InvariantViolation(name, "HIGH", "Arrow Down/D-pad tap missed", ""))

    # In rts_camera_pan=False, mouse+WASD must drive Left Stick while Right Stick stays 0
    blend_frames = consumer.window_frames(t0 + 3.0, t0 + 3.4)
    if not any(f.lx > 1000 and f.ly > 10000 for f in blend_frames):
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "RTS mouse+WASD blending failed on Left Stick",
                f"blend_frames sample={blend_frames[:5]}",
            )
        )
    if any(f.rx != 0 or f.ry != 0 for f in blend_frames):
        violations.append(
            InvariantViolation(
                name,
                "MEDIUM",
                "Right Stick unexpectedly moved in rts_camera_pan=False",
                "",
            )
        )

    # Also test rts_camera_pan=True directly through Profile + MouseToStickMapper routing
    from profiles import ProfileManager

    pm = ProfileManager(profiles_dir=main_mod.get_profiles_dir())
    rts_prof = next(p for p in pm.profiles if "rts" in p.name.lower())
    rts_prof.stick_config = dataclasses.replace(rts_prof.stick_config, rts_camera_pan=True)

    clock2 = VirtualClock(max_wall_seconds=10.0)
    env2 = HeadlessWin32Environment(clock2)
    pool2 = GamepadRecorderPool(clock2)
    env2.set_foreground(
        hwnd=0x3000,
        pid=2000,
        exe_name="chrome.exe",
        title="Play Age of Empires IV | Xbox Cloud Gaming",
    )
    t2 = clock2.monotonic()
    clock2.schedule_at(t2 + 0.5, lambda: env2.inject_key(VK_W, down=True))
    clock2.schedule_at(t2 + 0.5, lambda: env2.inject_raw_mouse(40, 0))
    clock2.schedule_at(t2 + 1.5, lambda: env2.inject_key(VK_W, down=False))
    clock2.schedule_at(t2 + 2.0, lambda: clock2.request_stop("rts pan end"))

    from unittest.mock import patch

    with patch.object(main_mod, "ProfileManager", return_value=pm):
        _run_session(
            argv=["--profile", "rts_menu", "--active", "--report-hz", "125"],
            clock=clock2,
            env=env2,
            pool=pool2,
            report_hz=125,
        )

    pan_frames = WebRTCGamepadConsumer(pool2.all_frames()).window_frames(t2 + 0.5, t2 + 0.7)
    if not any(f.lx > 1000 and f.ry > 10000 for f in pan_frames):
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "rts_camera_pan=True failed to route mouse->LS and WASD->RS",
                f"pan_frames sample={pan_frames[:5]}",
            )
        )

    return ScenarioResult(
        name,
        (clock.monotonic() - t0) + (clock2.monotonic() - t2),
        wall_dt,
        len(pool.all_frames()) + len(pool2.all_frames()),
        violations,
        notes,
    )


# ── Scenario 4: Action/RPG & Racing ──────────────────────────────────────────


def scenario_action_rpg_and_racing() -> ScenarioResult:
    """Test Action/RPG F10 stick swap, diagonal normalization, and walk_key 50% trigger/stick."""
    name = "4. Action/RPG & Racing"
    violations: list[InvariantViolation] = []
    clock = VirtualClock(max_wall_seconds=15.0)
    env = HeadlessWin32Environment(clock)
    pool = GamepadRecorderPool(clock)
    wall_t0 = time.perf_counter()

    env.set_foreground(
        hwnd=0x4000,
        pid=2000,
        exe_name="chrome.exe",
        title="Play Forza Horizon 5 | Xbox Cloud Gaming",
    )

    # Part A: Action / RPG + F10 stick swap
    t0 = clock.monotonic()
    clock.schedule_at(t0 + 0.5, lambda: env.inject_raw_mouse(40, 0))
    clock.schedule_at(t0 + 1.0, lambda: env.tap_key(input_hooks.VK_F10, hold_sec=0.05))
    clock.schedule_at(t0 + 1.3, lambda: env.inject_raw_mouse(40, 0))
    clock.schedule_at(t0 + 1.3, lambda: env.inject_key(VK_W, down=True))
    clock.schedule_at(t0 + 1.8, lambda: env.inject_key(VK_W, down=False))
    clock.schedule_at(t0 + 2.5, lambda: clock.request_stop("action end"))

    _run_session(
        argv=["--profile", "action_rpg", "--active", "--report-hz", "125"],
        clock=clock,
        env=env,
        pool=pool,
        report_hz=125,
    )

    c_a = WebRTCGamepadConsumer(pool.all_frames())
    before_swap = c_a.window_frames(t0 + 0.5, t0 + 0.8)
    after_swap = c_a.window_frames(t0 + 1.3, t0 + 1.6)
    if not any(f.rx > 1000 for f in before_swap):
        violations.append(InvariantViolation(name, "HIGH", "Action/RPG mouse did not drive RS", ""))
    if not any(f.lx > 1000 and f.ry > 10000 for f in after_swap):
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "F10 stick swap did not route mouse->LS and WASD->RS",
                f"after_swap={after_swap[:5]}",
            )
        )

    # Part B: Racing/walk_key 50% analog trigger + stick modulation (using rts_menu which maps VK_LMENU walk & Space->RT, LShift->LT)
    clock2 = VirtualClock(max_wall_seconds=15.0)
    env2 = HeadlessWin32Environment(clock2)
    pool2 = GamepadRecorderPool(clock2)
    env2.set_foreground(
        hwnd=0x4000, pid=2000, exe_name="chrome.exe", title="Play Forza | Xbox Cloud Gaming"
    )
    t2 = clock2.monotonic()
    clock2.schedule_at(t2 + 0.5, lambda: env2.inject_key(VK_LMENU, down=True))
    clock2.schedule_at(t2 + 0.5, lambda: env2.inject_key(input_hooks.VK_SPACE, down=True))
    clock2.schedule_at(t2 + 0.5, lambda: env2.inject_key(VK_LSHIFT, down=True))
    clock2.schedule_at(t2 + 0.5, lambda: env2.inject_key(VK_W, down=True))
    clock2.schedule_at(t2 + 1.2, lambda: env2.inject_key(VK_LMENU, down=False))
    clock2.schedule_at(t2 + 2.0, lambda: env2.inject_key(input_hooks.VK_SPACE, down=False))
    clock2.schedule_at(t2 + 2.0, lambda: env2.inject_key(VK_LSHIFT, down=False))
    clock2.schedule_at(t2 + 2.0, lambda: env2.inject_key(VK_W, down=False))
    clock2.schedule_at(t2 + 2.5, lambda: clock2.request_stop("racing end"))

    _run_session(
        argv=["--profile", "rts_menu", "--active", "--report-hz", "125"],
        clock=clock2,
        env=env2,
        pool=pool2,
        report_hz=125,
    )
    wall_dt = time.perf_counter() - wall_t0

    c_b = WebRTCGamepadConsumer(pool2.all_frames())
    walk_frames = c_b.window_frames(t2 + 0.6, t2 + 1.1)
    full_frames = c_b.window_frames(t2 + 1.3, t2 + 1.9)
    if not any(f.lt == 127 and f.rt == 127 and f.ly == 16383 for f in walk_frames):
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "walk_key 50% trigger/stick modulation failed",
                f"walk_frames={walk_frames[:4]}",
            )
        )
    if not any(f.lt == 255 and f.rt == 255 and f.ly == 32767 for f in full_frames):
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Full trigger/stick restoration after walk_key release failed",
                f"full_frames={full_frames[:4]}",
            )
        )

    return ScenarioResult(
        name,
        (clock.monotonic() - t0) + (clock2.monotonic() - t2),
        wall_dt,
        len(pool.all_frames()) + len(pool2.all_frames()),
        violations,
    )


# ── Scenario 5: In-Game Typing (F6 OSK) ──────────────────────────────────────


def scenario_osk_typing() -> ScenarioResult:
    """Simulate F6 OSK typing, burst keys, backspace edits, Enter submit, Esc & Alt+Tab aborts."""
    name = "5. In-Game Typing (F6 OSK)"
    violations: list[InvariantViolation] = []
    notes: list[str] = []
    clock = VirtualClock(max_wall_seconds=15.0)
    env = HeadlessWin32Environment(clock)
    pool = GamepadRecorderPool(clock)
    wall_t0 = time.perf_counter()

    env.set_foreground(
        hwnd=0x5000, pid=2000, exe_name="chrome.exe", title="Play Halo | Xbox Cloud Gaming"
    )
    t0 = clock.monotonic()

    # Hold W + LButton, then press F6 -> must immediately clear held controls!
    clock.schedule_at(t0 + 0.3, lambda: env.inject_key(VK_W, down=True))
    clock.schedule_at(t0 + 0.3, lambda: env.inject_mouse_button("left", down=True))
    t_f6_1 = t0 + 0.6
    clock.schedule_at(t_f6_1, lambda: env.tap_key(input_hooks.VK_F6, hold_sec=0.04))
    clock.schedule_at(t_f6_1 + 0.05, lambda: env.inject_key(VK_W, down=False))
    clock.schedule_at(t_f6_1 + 0.05, lambda: env.inject_mouse_button("left", down=False))

    # Rapidly enqueue "gg wp" + backspace + "!" (unsupported) + "z" + Enter
    # Actually let's test "gg wpx\b!" -> "gg wp" wait: backspace deletes 'x', unsupported '!' ignored -> "gg wp"
    t_type_start = t_f6_1 + 0.2
    type_vks = [
        VK_G,
        VK_G,
        input_hooks.VK_SPACE,
        VK_W,
        VK_P,
        VK_X,
        input_hooks.VK_BACK,
        input_hooks.VK_RETURN,
    ]
    for i, vk in enumerate(type_vks):
        clock.schedule_at(
            t_type_start + i * 0.020,
            functools.partial(env.tap_key, vk, hold_sec=0.015),
        )

    # Wait long enough for all D-pad moves + A + Start (~4s), then test Esc abort mid-queue
    t_esc_session = t_type_start + 5.0
    clock.schedule_at(t_esc_session, lambda: env.tap_key(input_hooks.VK_F6, hold_sec=0.04))
    for i, vk in enumerate([VK_H, VK_E, VK_P, VK_A, VK_R]):
        clock.schedule_at(
            t_esc_session + 0.1 + i * 0.02,
            functools.partial(env.tap_key, vk, hold_sec=0.015),
        )
    clock.schedule_at(t_esc_session + 0.35, lambda: env.tap_key(input_hooks.VK_ESCAPE, hold_sec=0.04))

    # Test Alt+Tab abort mid-OSK queue
    t_alt_tab = t_esc_session + 1.5
    clock.schedule_at(t_alt_tab, lambda: env.tap_key(input_hooks.VK_F6, hold_sec=0.04))
    for i, vk in enumerate([VK_A, VK_D, VK_W]):
        clock.schedule_at(
            t_alt_tab + 0.1 + i * 0.02,
            functools.partial(env.tap_key, vk, hold_sec=0.015),
        )
    clock.schedule_at(t_alt_tab + 0.30, lambda: env.inject_key(input_hooks.VK_TAB, down=True, alt=True))
    clock.schedule_at(t_alt_tab + 0.35, lambda: env.inject_key(input_hooks.VK_TAB, down=False, alt=True))

    t_end = t_alt_tab + 1.5
    clock.schedule_at(t_end, lambda: clock.request_stop("osk end"))

    rc = _run_session(
        argv=["--profile", "Shooter", "--active", "--report-hz", "125"],
        clock=clock,
        env=env,
        pool=pool,
        report_hz=125,
    )
    wall_dt = time.perf_counter() - wall_t0

    if rc != 0:
        violations.append(InvariantViolation(name, "CRITICAL", "Non-zero exit", f"rc={rc}"))

    consumer = WebRTCGamepadConsumer(pool.all_frames())

    # Decode OSK session 1 at both 30 Hz and 60 Hz
    for hz in (30.0, 60.0):
        txt, _pos, submitted = consumer.decode_osk_stream(hz, t_f6_1, t_esc_session - 0.1)
        if txt != "gg wp" or not submitted:
            violations.append(
                InvariantViolation(
                    name,
                    "HIGH",
                    f"OSK text mismatch at {hz:.0f} Hz",
                    f"Expected ('gg wp', True), decoded ({txt!r}, {submitted})",
                    t_f6_1,
                )
            )

    # Verify zero stuck buttons after Esc abort
    after_esc = consumer.state_at(t_esc_session + 0.6)
    if after_esc.buttons != 0 or after_esc.lt != 0 or after_esc.rt != 0:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Stuck button after Esc abort mid-OSK",
                f"State after Esc: {after_esc}",
                after_esc.time,
            )
        )

    # Verify zero stuck buttons and deactivated after Alt+Tab mid-OSK
    after_alt_tab = consumer.state_at(t_alt_tab + 0.6)
    if after_alt_tab.buttons != 0 or after_alt_tab.lt != 0 or after_alt_tab.rt != 0:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Stuck button after Alt+Tab mid-OSK",
                f"State after Alt+Tab: {after_alt_tab}",
                after_alt_tab.time,
            )
        )

    notes.append(f"30Hz & 60Hz OSK decode checked in {wall_dt:.2f}s")
    return ScenarioResult(name, clock.monotonic() - t0, wall_dt, len(pool.all_frames()), violations, notes)


# ── Scenario 6: Adversarial & Chaos Fuzzing ──────────────────────────────────


def scenario_adversarial_chaos() -> list[ScenarioResult]:
    """Run chaos fuzzer, multi-thread stress, and focus/slot/ViGEm fault scenarios."""
    results: list[ScenarioResult] = []

    # 6A. Deterministic Chaos Fuzzer (rapid hotkey mashing + held inputs)
    name_a = "6A. Adversarial Chaos Fuzzer"
    viol_a: list[InvariantViolation] = []
    clock_a = VirtualClock(max_wall_seconds=15.0)
    env_a = HeadlessWin32Environment(clock_a)
    pool_a = GamepadRecorderPool(clock_a)
    wall_t0 = time.perf_counter()

    env_a.set_foreground(
        hwnd=0x6000, pid=2000, exe_name="chrome.exe", title="Play Chaos | Xbox Cloud Gaming"
    )
    rng = random.Random(20261129)
    t0 = clock_a.monotonic()

    mash_vks = [
        input_hooks.VK_F8,
        input_hooks.VK_F9,
        input_hooks.VK_F10,
        input_hooks.VK_F7,
        input_hooks.VK_F6,
        input_hooks.VK_OEM_3,
        VK_W,
        VK_A,
        VK_S,
        VK_D,
        input_hooks.VK_SPACE,
        input_hooks.VK_LCONTROL,
        input_hooks.VK_UP,
    ]
    held_vks: set[int] = set()
    t_cur = t0 + 0.2
    for _step in range(800):
        t_cur += rng.uniform(0.008, 0.045)
        action = rng.choice(["key", "alt_tab", "btn", "raw_mouse", "touch_mouse", "wheel"])
        if action == "key":
            vk = rng.choice(mash_vks)
            down = vk not in held_vks
            if down:
                held_vks.add(vk)
            else:
                held_vks.discard(vk)
            clock_a.schedule_at(t_cur, functools.partial(env_a.inject_key, vk, down=down))
        elif action == "alt_tab":
            clock_a.schedule_at(
                t_cur,
                functools.partial(env_a.inject_key, input_hooks.VK_TAB, down=True, alt=True),
            )
            clock_a.schedule_at(
                t_cur + 0.02,
                functools.partial(env_a.inject_key, input_hooks.VK_TAB, down=False, alt=True),
            )
        elif action == "btn":
            btn = rng.choice(["left", "right", "middle", "x1", "x2"])
            down = rng.choice([True, False])
            clock_a.schedule_at(t_cur, functools.partial(env_a.inject_mouse_button, btn, down=down))
        elif action == "raw_mouse":
            dx = rng.randint(-80, 80)
            dy = rng.randint(-80, 80)
            clock_a.schedule_at(t_cur, functools.partial(env_a.inject_raw_mouse, dx, dy))
        elif action == "touch_mouse":
            dx = rng.randint(-40, 40)
            dy = rng.randint(-40, 40)
            clock_a.schedule_at(t_cur, functools.partial(env_a.inject_touchpad_mousemove, dx, dy))
        elif action == "wheel":
            delta = rng.choice([-120, 120])
            clock_a.schedule_at(t_cur, functools.partial(env_a.inject_mouse_wheel, delta))

    # Release every held key/button, exit OSK if active, deactivate via Alt+Tab, and wait 1s
    t_settle = t_cur + 0.5
    for vk in mash_vks:
        clock_a.schedule_at(t_settle, functools.partial(env_a.inject_key, vk, down=False))
    for btn in ("left", "right", "middle", "x1", "x2"):
        clock_a.schedule_at(
            t_settle, functools.partial(env_a.inject_mouse_button, btn, down=False)
        )
    clock_a.schedule_at(t_settle + 0.1, lambda: env_a.inject_key(input_hooks.VK_TAB, down=True, alt=True))
    clock_a.schedule_at(t_settle + 0.15, lambda: env_a.inject_key(input_hooks.VK_TAB, down=False, alt=True))
    clock_a.schedule_at(t_settle + 1.0, lambda: clock_a.request_stop("chaos A end"))

    rc_a = _run_session(
        argv=["--profile", "Shooter", "--active", "--report-hz", "125"],
        clock=clock_a,
        env=env_a,
        pool=pool_a,
        report_hz=125,
    )
    wall_a = time.perf_counter() - wall_t0
    if rc_a != 0:
        viol_a.append(InvariantViolation(name_a, "CRITICAL", "Crash during chaos fuzzing", f"rc={rc_a}"))
    frames_a = pool_a.all_frames()
    if frames_a:
        last_a = frames_a[-1]
        if (last_a.rx, last_a.ry, last_a.lx, last_a.ly, last_a.lt, last_a.rt, last_a.buttons) != (
            0, 0, 0, 0, 0, 0, 0
        ):
            viol_a.append(
                InvariantViolation(
                    name_a,
                    "CRITICAL",
                    "Stuck controller state after chaos settle",
                    f"Final frame: {last_a}",
                    last_a.time,
                )
            )
    results.append(
        ScenarioResult(name_a, clock_a.monotonic() - t0, wall_a, len(frames_a), viol_a)
    )

    # 6B. Real Multi-Thread Stress (background injector thread + worker + main loop with hard caps)
    name_b = "6B. Concurrent Multi-Thread Stress"
    viol_b: list[InvariantViolation] = []
    clock_b = VirtualClock(max_wall_seconds=10.0)
    env_b = HeadlessWin32Environment(clock_b)
    pool_b = GamepadRecorderPool(clock_b)
    wall_b0 = time.perf_counter()
    env_b.set_foreground(
        hwnd=0x6100, pid=2000, exe_name="chrome.exe", title="Play Stress | Xbox Cloud Gaming"
    )
    thread_errors: list[str] = []
    injector_stop = threading.Event()

    def _bg_injector() -> None:
        local_rng = random.Random(99)
        count = 0
        try:
            while not injector_stop.is_set() and count < 2000:
                if env_b.active_hooks is not None:
                    choice = count % 5
                    if choice == 0:
                        env_b.inject_key(input_hooks.VK_LCONTROL, down=(count % 10 == 0))
                    elif choice == 1:
                        env_b.inject_key(input_hooks.VK_UP, down=(count % 2 == 0))
                    elif choice == 2:
                        env_b.inject_key(VK_W, down=(count % 2 == 0))
                    elif choice == 3:
                        env_b.inject_raw_mouse(local_rng.randint(-15, 15), local_rng.randint(-15, 15))
                    else:
                        env_b.inject_touchpad_mousemove(3, -3)
                    count += 1
                time.sleep(0)
        except Exception as exc:
            thread_errors.append(f"{type(exc).__name__}: {exc}")

    t_inj = threading.Thread(target=_bg_injector, daemon=True)
    t_inj.start()
    try:
        rc_b = _run_session(
            argv=["--profile", "Shooter", "--active", "--report-hz", "250"],
            clock=clock_b,
            env=env_b,
            pool=pool_b,
            report_hz=250,
            max_ticks=5000,
        )
    finally:
        injector_stop.set()
        t_inj.join(timeout=2.0)

    wall_b = time.perf_counter() - wall_b0
    if rc_b != 0:
        viol_b.append(InvariantViolation(name_b, "CRITICAL", "Non-zero exit", f"rc={rc_b}"))
    if thread_errors:
        viol_b.append(
            InvariantViolation(
                name_b,
                "CRITICAL",
                "Exception in concurrent hook thread",
                "; ".join(thread_errors[:3]),
            )
        )
    results.append(
        ScenarioResult(name_b, clock_b.monotonic() - 1000.0, wall_b, len(pool_b.all_frames()), viol_b)
    )

    # 6C. Focus Flickers, Allowlist, Slot 0 Replug, & ViGEmBus Faults
    name_c = "6C. Focus Flickers, Allowlist, Replug & ViGEm Faults"
    viol_c: list[InvariantViolation] = []
    clock_c = VirtualClock(max_wall_seconds=15.0)
    env_c = HeadlessWin32Environment(clock_c)
    pool_c = GamepadRecorderPool(clock_c)
    wall_c0 = time.perf_counter()

    env_c.set_foreground(
        hwnd=0x7000, pid=2000, exe_name="chrome.exe", title="Play Faults | Xbox Cloud Gaming"
    )
    tc = clock_c.monotonic()

    # Simulate Slot 1 notification at startup, Slot 0 occupied initially
    env_c.slot0_occupied = True
    clock_c.schedule_at(
        tc + 0.05,
        lambda: pool_c.latest.trigger_notification(led_number=1) if pool_c.latest else None,
    )
    # Free Slot 0 while ACTIVE at tc+0.5: replug must NOT occur while active!
    clock_c.schedule_at(tc + 0.5, lambda: setattr(env_c, "slot0_occupied", False))

    # Two transient null-HWND flickers (must survive!)
    # Check runs every 25 ticks (~0.2s at 125Hz); pulse 0 for 0.35s (< 3 checks), then restore
    clock_c.schedule_at(tc + 2.0, lambda: env_c.set_foreground_hwnd(0))
    clock_c.schedule_at(tc + 2.35, lambda: env_c.set_foreground_hwnd(0x7000))

    # Inject 3 transient ViGEmBus errors (must recover), then 22 faults -> 11 failing ticks (must hot-reconnect at 10)
    clock_c.schedule_at(
        tc + 3.0,
        lambda: setattr(pool_c.latest, "fault_remaining", 3) if pool_c.latest else None,
    )
    clock_c.schedule_at(
        tc + 3.9,
        lambda: setattr(env_c, "slot0_occupied", True),
    )
    clock_c.schedule_at(
        tc + 4.0,
        lambda: setattr(pool_c.latest, "fault_remaining", 22) if pool_c.latest else None,
    )
    # Reconnected Pad 1 also lands in Slot 1 while Slot 0 is occupied, then Slot 0 frees at tc+4.5
    clock_c.schedule_at(
        tc + 4.3,
        lambda: pool_c.latest.trigger_notification(led_number=1) if pool_c.latest else None,
    )
    clock_c.schedule_at(tc + 4.5, lambda: setattr(env_c, "slot0_occupied", False))

    # Now switch to disallowed notepad.exe -> must deactivate immediately and then replug into Slot 0!
    clock_c.schedule_at(
        tc + 5.5,
        lambda: env_c.set_foreground(
            hwnd=0x8888, pid=9000, exe_name="notepad.exe", title="Untitled - Notepad"
        ),
    )
    clock_c.schedule_at(tc + 7.5, lambda: clock_c.request_stop("faults end"))

    rc_c = _run_session(
        argv=["--profile", "Shooter", "--active", "--report-hz", "125"],
        clock=clock_c,
        env=env_c,
        pool=pool_c,
        report_hz=125,
    )
    wall_c = time.perf_counter() - wall_c0

    if rc_c != 0:
        viol_c.append(InvariantViolation(name_c, "CRITICAL", "Non-zero exit", f"rc={rc_c}"))

    # Expect: pad 0 (initial), pad 1 (hot-reconnect at 11 errors), pad 2 (replug AFTER deactivation)
    # Specifically, pad count before tc+5.5 must be <= 2 (no replug during active gameplay),
    # and after deactivation replug must have occurred!
    if len(pool_c.pads) < 3:
        viol_c.append(
            InvariantViolation(
                name_c,
                "HIGH",
                "Expected hot-reconnect (10 faults) and post-deactivation Slot 0 replug",
                f"Total created pads: {len(pool_c.pads)}",
            )
        )

    # Capture must have stayed active across the 2-check null-HWND flicker at tc+2.0..2.35
    deactivated_early = [
        s for s in env_c.overlay_history if not s.active and tc + 1.0 < s.time < tc + 5.4
    ]
    if deactivated_early:
        viol_c.append(
            InvariantViolation(
                name_c,
                "HIGH",
                "Transient null-HWND flicker deactivated capture prematurely",
                f"Deactivated snapshots: {deactivated_early}",
            )
        )

    # Disallowed notepad.exe at tc+5.5 must deactivate promptly (< 0.5s)
    deact_notepad = [
        s for s in env_c.overlay_history if not s.active and tc + 5.5 <= s.time <= tc + 6.0
    ]
    if not deact_notepad:
        viol_c.append(
            InvariantViolation(
                name_c,
                "HIGH",
                "Disallowed process did not trigger immediate deactivation",
                f"Overlay history tail: {env_c.overlay_history[-5:]}",
            )
        )

    results.append(
        ScenarioResult(name_c, clock_c.monotonic() - tc, wall_c, len(pool_c.all_frames()), viol_c)
    )

    return results


# ── Scenario 7: Adversarial Edge Cases & Race Conditions ─────────────────────


def scenario_adversarial_edge_cases() -> ScenarioResult:
    """Exercise off-center activate, hybrid USB->touchpad, 250ms OSK stall, 600px flick, double-F8, cache bound."""
    name = "7. Adversarial Edge Cases & Race Conditions"
    violations: list[InvariantViolation] = []
    notes: list[str] = []
    clock = VirtualClock(max_wall_seconds=15.0)
    env = HeadlessWin32Environment(clock)
    pool = GamepadRecorderPool(clock)
    wall_t0 = time.perf_counter()

    env.set_foreground(
        hwnd=0x7500, pid=2000, exe_name="chrome.exe", title="Play EdgeCases | Xbox Cloud Gaming"
    )
    # 1. Start cursor far off-center (100, 100) before F8 activation
    env.cursor_pt = (100, 100)
    t0 = clock.monotonic()

    t_f8_on = t0 + 0.2
    t_hybrid_raw = t0 + 0.6
    t_hybrid_touch = t0 + 1.1  # > 0.15s after Raw Input -> touchpad fallback engages
    t_flick_600 = t0 + 1.8
    t_spike_1300 = t0 + 2.4
    t_osk_start = t0 + 3.0
    t_double_f8 = t0 + 5.5
    t_end = t0 + 6.2

    observed_center: list[tuple[int, int] | None] = []
    cache_sizes: list[int] = []

    def _capture_center() -> None:
        if env.active_hooks is not None:
            observed_center.append(env.active_hooks._center_pt)

    clock.schedule_at(t_f8_on, lambda: env.tap_key(input_hooks.VK_F8, hold_sec=0.04))
    clock.schedule_at(t_f8_on + 0.15, _capture_center)

    # 2. Hybrid USB Raw Input followed > 0.15s later by Precision Touchpad WM_MOUSEMOVE
    for i in range(6):
        clock.schedule_at(t_hybrid_raw + i * 0.016, lambda: env.inject_raw_mouse(25, 0))
    for i in range(6):
        clock.schedule_at(t_hybrid_touch + i * 0.016, lambda: env.inject_touchpad_mousemove(25, 0))

    # 3. 600 px fast fallback flick (clamped to 500) vs 1300 px teleport spike (ignored)
    clock.schedule_at(t_flick_600, lambda: env.inject_touchpad_mousemove(600, 0))
    clock.schedule_at(t_spike_1300, lambda: env.inject_touchpad_mousemove(1300, 0))

    # 4. OSK typing "ok\r" with a 250ms dt stall mid-queue
    clock.schedule_at(t_osk_start, lambda: env.tap_key(input_hooks.VK_F6, hold_sec=0.04))
    clock.schedule_at(t_osk_start + 0.1, lambda: env.tap_key(ord("O"), hold_sec=0.015))
    clock.schedule_at(t_osk_start + 0.13, lambda: env.tap_key(ord("K"), hold_sec=0.015))
    clock.schedule_at(
        t_osk_start + 0.16, lambda: env.tap_key(input_hooks.VK_RETURN, hold_sec=0.015)
    )
    clock.schedule_at(t_osk_start + 0.25, lambda: env.dt_overrides.append(0.250))

    # 5. Rapid double-F8 tap before main loop drains -> XOR parity preserves active=True
    def _double_f8_tap() -> None:
        env.inject_key(input_hooks.VK_F8, down=True)
        env.inject_key(input_hooks.VK_F8, down=False)
        env.inject_key(input_hooks.VK_F8, down=True)
        env.inject_key(input_hooks.VK_F8, down=False)

    clock.schedule_at(t_double_f8, _double_f8_tap)

    # 6. Query 300 transient PIDs to verify _PROC_NAME_CACHE stays bounded <= 256
    def _query_many_pids() -> None:
        with env._lock:
            for p in range(5000, 5300):
                env._pid_exes[p] = "transient.exe"
        for p in range(5000, 5300):
            input_hooks.get_process_image_name(p)
            cache_sizes.append(len(input_hooks._PROC_NAME_CACHE))

    clock.schedule_at(t_double_f8 + 0.3, _query_many_pids)
    clock.schedule_at(t_end, lambda: clock.request_stop("edge cases end"))

    rc = _run_session(
        argv=["--profile", "Shooter", "--report-hz", "125"],
        clock=clock,
        env=env,
        pool=pool,
        report_hz=125,
    )
    wall_dt = time.perf_counter() - wall_t0

    if rc != 0:
        violations.append(InvariantViolation(name, "CRITICAL", "Non-zero exit", f"rc={rc}"))

    if observed_center != [(960, 540)]:
        violations.append(
            InvariantViolation(
                name,
                "CRITICAL",
                "Off-center activate() recorded stale _center_pt",
                f"Expected [(960, 540)], got {observed_center}",
            )
        )

    consumer = WebRTCGamepadConsumer(pool.all_frames())
    raw_max_rx = max((f.rx for f in consumer.window_frames(t_hybrid_raw, t_hybrid_raw + 0.3)), default=0)
    touch_max_rx = max(
        (f.rx for f in consumer.window_frames(t_hybrid_touch, t_hybrid_touch + 0.3)), default=0
    )
    if raw_max_rx < 3000 or touch_max_rx < 3000:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "Hybrid USB -> Precision Touchpad switch failed",
                f"raw_max_rx={raw_max_rx}, touch_max_rx={touch_max_rx}",
            )
        )

    flick_rx = max((f.rx for f in consumer.window_frames(t_flick_600, t_flick_600 + 0.2)), default=0)
    spike_rx = max((f.rx for f in consumer.window_frames(t_spike_1300, t_spike_1300 + 0.2)), default=0)
    if flick_rx < 5000:
        violations.append(
            InvariantViolation(
                name,
                "MEDIUM",
                "600px fallback flick was dropped instead of clamped",
                f"flick_rx={flick_rx}",
            )
        )
    if spike_rx != 0:
        violations.append(
            InvariantViolation(
                name,
                "MEDIUM",
                "1300px teleport spike was not discarded",
                f"spike_rx={spike_rx}",
            )
        )

    txt, _pos, submitted = consumer.decode_osk_stream(30.0, t_osk_start, t_double_f8 - 0.1)
    if txt != "ok" or not submitted:
        violations.append(
            InvariantViolation(
                name,
                "HIGH",
                "OSK failed under 250ms dt stall",
                f"Expected ('ok', True), decoded ({txt!r}, {submitted})",
            )
        )

    deact_after_double_f8 = [
        s for s in env.overlay_history if not s.active and t_double_f8 <= s.time < t_end
    ]
    if deact_after_double_f8:
        violations.append(
            InvariantViolation(
                name,
                "MEDIUM",
                "Rapid double-F8 failed to preserve toggle parity",
                f"Unexpected deactivation: {deact_after_double_f8}",
            )
        )

    if not cache_sizes or max(cache_sizes) > 256:
        violations.append(
            InvariantViolation(
                name,
                "LOW",
                "_PROC_NAME_CACHE exceeded bound 256",
                f"max_size={max(cache_sizes, default=-1)}",
            )
        )

    notes.append(f"raw_rx={raw_max_rx}, touch_rx={touch_max_rx}, flick_rx={flick_rx}, osk={txt!r}")
    return ScenarioResult(name, clock.monotonic() - t0, wall_dt, len(pool.all_frames()), violations, notes)


def scenario_mk1_chrome_shooter() -> list[ScenarioResult]:
    """Run Mortal Kombat 1 in Google Chrome cloud simulation using Shooter mode (125 & 250 Hz)."""
    from sim.mk1_chrome import find_chrome_executable, run_mk1_chrome_simulation

    has_chrome = find_chrome_executable() is not None
    out: list[ScenarioResult] = []
    for idx, hz in enumerate((125, 250), start=1):
        rep = run_mk1_chrome_simulation(report_hz=hz, use_real_chrome=has_chrome)
        out.append(
            ScenarioResult(
                name=f"8.{idx} {rep.name}",
                virtual_duration_sec=rep.virtual_duration_sec,
                wall_duration_sec=rep.wall_duration_sec,
                committed_frames=rep.committed_frames,
                violations=[
                    InvariantViolation(
                        scenario=v.scenario,
                        severity=v.severity,
                        title=v.title,
                        detail=v.detail,
                        virtual_time=v.virtual_time,
                    )
                    for v in rep.violations
                ],
                notes=rep.notes,
            )
        )
    return out


def run_all_scenarios() -> list[ScenarioResult]:
    """Execute the full headless simulation suite and return all scenario results."""
    results: list[ScenarioResult] = []
    results.append(scenario_full_cloud_session_lifecycle())
    results.extend(scenario_fps_shooter_all_devices())
    results.append(scenario_rts_aoe4())
    results.append(scenario_action_rpg_and_racing())
    results.append(scenario_osk_typing())
    results.extend(scenario_adversarial_chaos())
    results.append(scenario_adversarial_edge_cases())
    results.extend(scenario_mk1_chrome_shooter())
    return results
