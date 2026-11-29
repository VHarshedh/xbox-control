"""Recording virtual VX360Gamepad and simulated 30/60 Hz Xbox Cloud Gaming WebRTC consumer."""

from __future__ import annotations

import bisect
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import vgamepad_compat  # noqa: F401  # isort: skip
import vgamepad as vg

from osk_typer import INITIAL_CURSOR, OSK_GRID
from sim.virtual_env import VirtualClock


@dataclass
class _GamepadReport:
    """Mutable report structure mirroring vgamepad's XUSB_REPORT."""

    sThumbRX: int = 0
    sThumbRY: int = 0
    sThumbLX: int = 0
    sThumbLY: int = 0
    bLeftTrigger: int = 0
    bRightTrigger: int = 0
    wButtons: int = 0


@dataclass(frozen=True, slots=True)
class GamepadFrame:
    """Immutable snapshot of a committed virtual controller report."""

    time: float
    rx: int
    ry: int
    lx: int
    ly: int
    lt: int
    rt: int
    buttons: int


class RecordingVX360Gamepad:
    """Drop-in VX360Gamepad that records every committed update() with virtual timestamps."""

    def __init__(self, clock: VirtualClock) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self.report = _GamepadReport()
        self.frames: list[GamepadFrame] = []
        self.callbacks: list[Callable[..., Any]] = []
        self.fault_remaining: int = 0
        self.fault_message: str = "Simulated ViGEmBus write failure"
        self.uncommitted_writes: int = 0
        self.update_count: int = 0
        self.reset_count: int = 0

    def left_joystick(self, *, x_value: int, y_value: int) -> None:
        with self._lock:
            self.report.sThumbLX = max(-32768, min(32767, int(x_value)))
            self.report.sThumbLY = max(-32768, min(32767, int(y_value)))
            self.uncommitted_writes += 1

    def right_joystick(self, *, x_value: int, y_value: int) -> None:
        with self._lock:
            self.report.sThumbRX = max(-32768, min(32767, int(x_value)))
            self.report.sThumbRY = max(-32768, min(32767, int(y_value)))
            self.uncommitted_writes += 1

    def left_trigger(self, value: int) -> None:
        with self._lock:
            self.report.bLeftTrigger = max(0, min(255, int(value)))
            self.uncommitted_writes += 1

    def right_trigger(self, value: int) -> None:
        with self._lock:
            self.report.bRightTrigger = max(0, min(255, int(value)))
            self.uncommitted_writes += 1

    def press_button(self, *, button: vg.XUSB_BUTTON | int) -> None:
        with self._lock:
            self.report.wButtons |= int(button)
            self.uncommitted_writes += 1

    def release_button(self, *, button: vg.XUSB_BUTTON | int) -> None:
        with self._lock:
            self.report.wButtons &= ~int(button)
            self.uncommitted_writes += 1

    def reset(self) -> None:
        with self._lock:
            self.report = _GamepadReport()
            self.reset_count += 1
            self.uncommitted_writes += 1

    def update(self) -> None:
        with self._lock:
            if self.fault_remaining > 0:
                self.fault_remaining -= 1
                raise RuntimeError(self.fault_message)
            self.update_count += 1
            self.uncommitted_writes = 0
            self.frames.append(
                GamepadFrame(
                    time=self._clock.monotonic(),
                    rx=self.report.sThumbRX,
                    ry=self.report.sThumbRY,
                    lx=self.report.sThumbLX,
                    ly=self.report.sThumbLY,
                    lt=self.report.bLeftTrigger,
                    rt=self.report.bRightTrigger,
                    buttons=self.report.wButtons,
                )
            )

    def register_notification(self, callback: Callable[..., Any]) -> None:
        with self._lock:
            if callback not in self.callbacks:
                self.callbacks.append(callback)

    def unregister_notification(self) -> None:
        with self._lock:
            self.callbacks.clear()

    def trigger_notification(
        self,
        *,
        large_motor: int = 0,
        small_motor: int = 0,
        led_number: int = 0,
    ) -> None:
        with self._lock:
            cbs = list(self.callbacks)
        for cb in cbs:
            cb(None, None, large_motor, small_motor, led_number, None)


class GamepadRecorderPool:
    """Tracks every RecordingVX360Gamepad created during a simulation (including re-plugs)."""

    def __init__(self, clock: VirtualClock) -> None:
        self.clock = clock
        self.pads: list[RecordingVX360Gamepad] = []

    def create(self) -> RecordingVX360Gamepad:
        pad = RecordingVX360Gamepad(self.clock)
        self.pads.append(pad)
        return pad

    @property
    def latest(self) -> RecordingVX360Gamepad | None:
        return self.pads[-1] if self.pads else None

    def all_frames(self) -> list[GamepadFrame]:
        merged: list[GamepadFrame] = []
        for p in self.pads:
            merged.extend(p.frames)
        merged.sort(key=lambda f: f.time)
        return merged


@dataclass(frozen=True, slots=True)
class Pulse:
    """Observed button press/release interval."""

    start: float
    end: float
    duration: float


class WebRTCGamepadConsumer:
    """Simulates Chrome navigator.getGamepads() polling at 30 Hz or 60 Hz over WebRTC."""

    def __init__(self, frames: list[GamepadFrame]) -> None:
        self.frames = sorted(frames, key=lambda f: f.time)
        self._times = [f.time for f in self.frames]

    def state_at(self, t: float) -> GamepadFrame:
        if not self.frames:
            return GamepadFrame(time=t, rx=0, ry=0, lx=0, ly=0, lt=0, rt=0, buttons=0)
        idx = bisect.bisect_right(self._times, t) - 1
        if idx < 0:
            return GamepadFrame(time=t, rx=0, ry=0, lx=0, ly=0, lt=0, rt=0, buttons=0)
        f = self.frames[idx]
        return GamepadFrame(
            time=t,
            rx=f.rx,
            ry=f.ry,
            lx=f.lx,
            ly=f.ly,
            lt=f.lt,
            rt=f.rt,
            buttons=f.buttons,
        )

    def sample(self, hz: float, t_start: float, t_end: float) -> list[GamepadFrame]:
        dt = 1.0 / float(hz)
        out: list[GamepadFrame] = []
        t = float(t_start)
        while t <= t_end + 1e-9:
            out.append(self.state_at(t))
            t += dt
        return out

    @staticmethod
    def extract_pulses(frames: list[GamepadFrame], button: int) -> list[Pulse]:
        pulses: list[Pulse] = []
        mask = int(button)
        down_t: float | None = None
        for f in frames:
            pressed = bool(f.buttons & mask)
            if pressed and down_t is None:
                down_t = f.time
            elif not pressed and down_t is not None:
                pulses.append(Pulse(start=down_t, end=f.time, duration=f.time - down_t))
                down_t = None
        if down_t is not None and frames:
            end_t = frames[-1].time
            pulses.append(Pulse(start=down_t, end=end_t, duration=end_t - down_t))
        return pulses

    def committed_pulses(self, button: int, t_start: float, t_end: float) -> list[Pulse]:
        window = [f for f in self.frames if t_start - 1e-9 <= f.time <= t_end + 1e-9]
        if window and window[0].time > t_start:
            window.insert(0, self.state_at(t_start))
        return self.extract_pulses(window, button)

    def sampled_pulses(
        self,
        hz: float,
        button: int,
        t_start: float,
        t_end: float,
    ) -> list[Pulse]:
        return self.extract_pulses(self.sample(hz, t_start, t_end), button)

    def find_dropped_taps(
        self,
        hz: float,
        button: int,
        t_start: float,
        t_end: float,
    ) -> list[Pulse]:
        """Return committed pulses that were completely missed by the hz-Hz consumer."""
        committed = self.committed_pulses(button, t_start, t_end)
        samples = self.sample(hz, t_start, t_end)
        mask = int(button)
        dropped: list[Pulse] = []
        for p in committed:
            observed = any(
                (s.buttons & mask) and (p.start - 1e-9 <= s.time <= p.end + 1e-9)
                for s in samples
            )
            if not observed:
                dropped.append(p)
        return dropped

    def window_frames(self, t_start: float, t_end: float) -> list[GamepadFrame]:
        return [f for f in self.frames if t_start - 1e-9 <= f.time <= t_end + 1e-9]

    def decode_osk_stream(
        self,
        hz: float,
        t_start: float,
        t_end: float,
    ) -> tuple[str, tuple[int, int], bool]:
        """Reconstruct typed text, final cursor pos, and submit state from sampled OSK input."""
        samples = self.sample(hz, t_start, t_end)
        row, col = INITIAL_CURSOR
        typed: list[str] = []
        submitted = False
        prev_buttons = 0

        d_up = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP)
        d_down = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN)
        d_left = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT)
        d_right = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT)
        btn_a = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
        btn_y = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)
        btn_x = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
        btn_start = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_START)

        for s in samples:
            rising = s.buttons & ~prev_buttons
            if rising & d_up:
                row = (row - 1) % len(OSK_GRID)
            if rising & d_down:
                row = (row + 1) % len(OSK_GRID)
            if rising & d_left:
                col = (col - 1) % len(OSK_GRID[row])
            if rising & d_right:
                col = (col + 1) % len(OSK_GRID[row])
            if rising & btn_a:
                typed.append(OSK_GRID[row][col])
            if rising & btn_y:
                typed.append(" ")
            if rising & btn_x and typed:
                typed.pop()
            if rising & btn_start:
                submitted = True
            prev_buttons = s.buttons

        return "".join(typed), (row, col), submitted
