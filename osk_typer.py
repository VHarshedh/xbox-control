"""On-Screen Keyboard (OSK) typer for Xbox Cloud Gaming / Xbox Series X OSK.

Represents the Xbox Series X QWERTY on-screen keyboard grid, calculates
shortest D-pad navigation paths, handles hardware shortcuts (Space, Backspace,
Enter/Submit), and provides a non-blocking step engine enforcing WebRTC-safe
hold and release-gap timings.
"""

from __future__ import annotations

import collections
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any

import vgamepad_compat  # noqa: F401  # isort: skip
import vgamepad as vg

logger = logging.getLogger("osk_typer")

# ── Xbox Series X QWERTY OSK Grid Definition ────────────────────────────────

OSK_GRID: tuple[str, ...] = (
    "1234567890",
    "qwertyuiop",
    "asdfghjkl'",
    "zxcvbnm,.-",
)

INITIAL_CURSOR: tuple[int, int] = (1, 0)  # Starts at 'q' (row=1, col=0)
DEFAULT_HOLD_DURATION: float = 0.050      # 50 ms hold duration (>= 48 ms at 125/250 Hz for 30 Hz WebRTC)
DEFAULT_GAP_DURATION: float = 0.050       # 50 ms inter-key release gap

# Build character to (row, col) coordinates lookup table
_CHAR_MAP: dict[str, tuple[int, int]] = {}
for _r_idx, _row_str in enumerate(OSK_GRID):
    for _c_idx, _ch in enumerate(_row_str):
        _CHAR_MAP[_ch] = (_r_idx, _c_idx)
        if _ch.isalpha():
            _CHAR_MAP[_ch.upper()] = (_r_idx, _c_idx)

# Punctuation / token aliases
_CHAR_MAP.update(
    {
        "COMMA": (3, 7),
        "VK_OEM_COMMA": (3, 7),
        "PERIOD": (3, 8),
        "DOT": (3, 8),
        "VK_OEM_PERIOD": (3, 8),
        "MINUS": (3, 9),
        "HYPHEN": (3, 9),
        "VK_OEM_MINUS": (3, 9),
        "APOSTROPHE": (2, 9),
        "QUOTE": (2, 9),
        "VK_OEM_7": (2, 9),
    }
)

# Hardware shortcut button mappings (these do not move the cursor)
_HARDWARE_SHORTCUTS: dict[str, vg.XUSB_BUTTON] = {
    " ": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
    "SPACE": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
    "VK_SPACE": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
    "\b": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
    "BACK": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
    "BACKSPACE": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
    "VK_BACK": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
    "\r": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
    "\n": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
    "\r\n": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
    "ENTER": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
    "RETURN": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
    "VK_RETURN": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
    "VK_ENTER": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
}

_SUBMIT_KEYS: frozenset[str] = frozenset(
    {"\r", "\n", "\r\n", "ENTER", "RETURN", "VK_RETURN", "VK_ENTER"}
)


class OskState(Enum):
    """OSK state machine execution states."""

    IDLE = "IDLE"
    HOLD = "HOLD"
    GAP = "GAP"


@dataclass(slots=True)
class OskAction:
    """A single gamepad action (D-pad move, select A press, or shortcut)."""

    button: vg.XUSB_BUTTON | int
    target_pos: tuple[int, int] | None = None
    is_submit: bool = False


class OskNavigator:
    """Manages Xbox OSK cursor state, path calculation, and WebRTC-safe stepping."""

    def __init__(
        self,
        hold_duration: float = DEFAULT_HOLD_DURATION,
        gap_duration: float = DEFAULT_GAP_DURATION,
    ) -> None:
        """Initialize the OSK navigator.

        Args:
            hold_duration: Button press hold duration in seconds (default 40ms).
            gap_duration: Inter-action release gap in seconds (default 40ms).
        """
        self._hold_duration: float = float(hold_duration)
        self._gap_duration: float = float(gap_duration)

        self._cursor_row: int = INITIAL_CURSOR[0]
        self._cursor_col: int = INITIAL_CURSOR[1]

        self._key_queue: collections.deque[str] = collections.deque()
        self._action_queue: collections.deque[OskAction] = collections.deque()

        self._current_action: OskAction | None = None
        self._state: OskState = OskState.IDLE
        self._timer: float = 0.0
        self._has_submitted: bool = False

    # ── Properties ───────────────────────────────────────────────────────────

    @property
    def cursor(self) -> tuple[int, int]:
        """Current (row, col) cursor position on the virtual keyboard."""
        return (self._cursor_row, self._cursor_col)

    @property
    def cursor_pos(self) -> tuple[int, int]:
        """Alias for cursor property."""
        return (self._cursor_row, self._cursor_col)

    @property
    def row(self) -> int:
        """Current cursor row."""
        return self._cursor_row

    @property
    def col(self) -> int:
        """Current cursor column."""
        return self._cursor_col

    @property
    def state(self) -> OskState:
        """Current state machine state (IDLE, HOLD, GAP)."""
        return self._state

    @property
    def timer(self) -> float:
        """Elapsed time in current state."""
        return self._timer

    @property
    def hold_duration(self) -> float:
        """Configured hold duration in seconds."""
        return self._hold_duration

    @hold_duration.setter
    def hold_duration(self, value: float) -> None:
        if value < 0:
            raise ValueError("hold_duration cannot be negative")
        self._hold_duration = float(value)

    @property
    def gap_duration(self) -> float:
        """Configured gap duration in seconds."""
        return self._gap_duration

    @gap_duration.setter
    def gap_duration(self, value: float) -> None:
        if value < 0:
            raise ValueError("gap_duration cannot be negative")
        self._gap_duration = float(value)

    @property
    def queue(self) -> list[str]:
        """List of pending characters queued for typing."""
        return list(self._key_queue)

    @property
    def submitted(self) -> bool:
        """True if an Enter/submit key has finished processing."""
        return self._has_submitted

    # ── Coordinates and Path Calculation ─────────────────────────────────────

    @staticmethod
    def get_char_pos(char: str) -> tuple[int, int]:
        """Lookup grid coordinates (row, col) for a character.

        Raises:
            ValueError: If character is not present in the OSK grid.
        """
        if char in _CHAR_MAP:
            return _CHAR_MAP[char]
        if len(char) == 1 and char.lower() in _CHAR_MAP:
            return _CHAR_MAP[char.lower()]
        raise ValueError(f"Character {char!r} not found in Xbox OSK grid")

    def calculate_dpad_moves(
        self,
        start: tuple[int, int] | str,
        target: tuple[int, int] | str,
    ) -> list[vg.XUSB_BUTTON]:
        """Calculate the sequence of D-pad buttons to move from start to target.

        Vertical moves (DPAD_DOWN / DPAD_UP) are performed first, followed
        by horizontal moves (DPAD_RIGHT / DPAD_LEFT).
        """
        s = self.get_char_pos(start) if isinstance(start, str) else start
        t = self.get_char_pos(target) if isinstance(target, str) else target

        dr = t[0] - s[0]
        dc = t[1] - s[1]
        moves: list[vg.XUSB_BUTTON] = []

        # Vertical navigation
        if dr > 0:
            moves.extend([vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN] * dr)
        elif dr < 0:
            moves.extend([vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP] * abs(dr))

        # Horizontal navigation
        if dc > 0:
            moves.extend([vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT] * dc)
        elif dc < 0:
            moves.extend([vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT] * abs(dc))

        return moves

    def calculate_path(
        self,
        start: tuple[int, int] | str,
        target: tuple[int, int] | str,
        include_a: bool = False,
    ) -> list[vg.XUSB_BUTTON]:
        """Calculate navigation path between two points or characters.

        Args:
            start: Starting coordinates (row, col) or character string.
            target: Target coordinates (row, col) or character string.
            include_a: If True, appends XUSB_GAMEPAD_A to the path.
        """
        moves = self.calculate_dpad_moves(start, target)
        if include_a:
            moves.append(vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
        return moves

    def get_actions_for_char(
        self,
        char: str,
        from_pos: tuple[int, int] | None = None,
    ) -> list[vg.XUSB_BUTTON]:
        """Return the sequence of gamepad buttons triggered when typing char."""
        if char in _HARDWARE_SHORTCUTS:
            return [_HARDWARE_SHORTCUTS[char]]
        start = from_pos if from_pos is not None else self.cursor
        moves = self.calculate_dpad_moves(start, char)
        moves.append(vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
        return moves

    # ── Queue Management ─────────────────────────────────────────────────────

    def enqueue_key(self, char: str) -> bool:
        """Enqueue a single character or shortcut for OSK typing.

        Returns:
            True if accepted, False if the character is unsupported.
        """
        if char in _HARDWARE_SHORTCUTS:
            self._key_queue.append(char)
            return True

        if len(char) == 1 and (char in _CHAR_MAP or char.lower() in _CHAR_MAP):
            self._key_queue.append(char)
            return True

        if char in _CHAR_MAP:
            self._key_queue.append(char)
            return True

        # If a string with multiple characters was passed to enqueue_key, delegate to enqueue_text
        if len(char) > 1 and char not in _HARDWARE_SHORTCUTS and char not in _CHAR_MAP:
            all_ok = True
            for c in char:
                if not self.enqueue_key(c):
                    all_ok = False
            return all_ok

        logger.warning("OSK: character %r is not supported on Xbox OSK grid; skipped", char)
        return False

    def enqueue_text(self, text: str) -> None:
        """Enqueue a string of characters to be typed sequentially."""
        for char in text:
            self.enqueue_key(char)

    def is_busy(self) -> bool:
        """Return True if the typer is executing an action or has queued items."""
        return (
            self._state != OskState.IDLE
            or self._current_action is not None
            or bool(self._action_queue)
            or bool(self._key_queue)
        )

    def has_submitted(self) -> bool:
        """Return True if Enter/submit has been executed, signalling OSK exit."""
        return self._has_submitted

    def clear_submitted(self) -> None:
        """Clear the submitted flag."""
        self._has_submitted = False

    def reset(self, gamepad: Any = None) -> None:
        """Clear all queues, reset state machine, and restore cursor to (1, 0).

        If gamepad is supplied and a button was held down, releases it.
        """
        if gamepad is not None and self._current_action is not None and self._state == OskState.HOLD:
            self._release(gamepad, self._current_action.button)

        self._key_queue.clear()
        self._action_queue.clear()
        self._current_action = None
        self._state = OskState.IDLE
        self._timer = 0.0
        self._cursor_row = INITIAL_CURSOR[0]
        self._cursor_col = INITIAL_CURSOR[1]
        self._has_submitted = False

    # ── State Machine Engine ─────────────────────────────────────────────────

    def _generate_actions_for_key(self, char: str) -> None:
        """Decompose a single key/character into discrete OskActions."""
        if char in _HARDWARE_SHORTCUTS:
            btn = _HARDWARE_SHORTCUTS[char]
            is_sub = char in _SUBMIT_KEYS
            self._action_queue.append(
                OskAction(button=btn, target_pos=None, is_submit=is_sub)
            )
            return

        target_row, target_col = self.get_char_pos(char)
        start_row, start_col = self._cursor_row, self._cursor_col

        dr = target_row - start_row
        dc = target_col - start_col

        # Vertical actions
        if dr > 0:
            for step_idx in range(1, dr + 1):
                self._action_queue.append(
                    OskAction(
                        button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
                        target_pos=(start_row + step_idx, start_col),
                    )
                )
        elif dr < 0:
            for step_idx in range(1, abs(dr) + 1):
                self._action_queue.append(
                    OskAction(
                        button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
                        target_pos=(start_row - step_idx, start_col),
                    )
                )

        intermediate_row = target_row
        # Horizontal actions
        if dc > 0:
            for step_idx in range(1, dc + 1):
                self._action_queue.append(
                    OskAction(
                        button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
                        target_pos=(intermediate_row, start_col + step_idx),
                    )
                )
        elif dc < 0:
            for step_idx in range(1, abs(dc) + 1):
                self._action_queue.append(
                    OskAction(
                        button=vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
                        target_pos=(intermediate_row, start_col - step_idx),
                    )
                )

        # Press 'A' to commit character
        self._action_queue.append(
            OskAction(
                button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
                target_pos=(target_row, target_col),
            )
        )

    def _load_next_action(self) -> None:
        """Pop the next action from action_queue, or generate from key_queue."""
        if not self._action_queue and self._key_queue:
            char = self._key_queue.popleft()
            self._generate_actions_for_key(char)

        if self._action_queue:
            self._current_action = self._action_queue.popleft()
        else:
            self._current_action = None

    @staticmethod
    def _press(gamepad: Any, button: vg.XUSB_BUTTON | int) -> None:
        """Press gamepad button and trigger update."""
        if hasattr(gamepad, "press_button"):
            gamepad.press_button(button=button)
        if hasattr(gamepad, "update"):
            gamepad.update()

    @staticmethod
    def _release(gamepad: Any, button: vg.XUSB_BUTTON | int) -> None:
        """Release gamepad button and trigger update."""
        if hasattr(gamepad, "release_button"):
            gamepad.release_button(button=button)
        if hasattr(gamepad, "update"):
            gamepad.update()

    def step(self, gamepad: Any, dt: float) -> bool:
        """Advance the OSK state machine by dt seconds.

        Enforces:
        - Hold duration (40 ms) where button is pressed.
        - Release gap (40 ms) where all buttons are released.

        Args:
            gamepad: Virtual controller instance (vgamepad or mock).
            dt: Delta time elapsed in seconds.

        Returns:
            True if busy (more actions pending or executing), False if idle.
        """
        if dt <= 0:
            return self.is_busy()

        # If idle, try loading the next action
        if self._current_action is None:
            self._load_next_action()
            if self._current_action is None:
                self._state = OskState.IDLE
                return False

            self._state = OskState.HOLD
            self._timer = 0.0
            self._press(gamepad, self._current_action.button)

        remaining = dt
        while remaining > 0 and self._current_action is not None:
            if self._state == OskState.HOLD:
                needed = self._hold_duration - self._timer
                if remaining < needed:
                    self._timer += remaining
                    remaining = 0.0
                else:
                    remaining -= needed
                    self._timer = 0.0
                    self._release(gamepad, self._current_action.button)
                    self._state = OskState.GAP
                    if self._current_action.is_submit:
                        self._has_submitted = True

            elif self._state == OskState.GAP:
                needed = self._gap_duration - self._timer
                if remaining < needed:
                    self._timer += remaining
                    remaining = 0.0
                else:
                    remaining -= needed
                    self._timer = 0.0

                    # Action finished: update cursor position
                    if self._current_action.target_pos is not None:
                        self._cursor_row, self._cursor_col = self._current_action.target_pos

                    self._current_action = None

                    # Check for subsequent action
                    self._load_next_action()
                    if self._current_action is not None:
                        self._state = OskState.HOLD
                        self._press(gamepad, self._current_action.button)
                    else:
                        self._state = OskState.IDLE
                        remaining = 0.0

            elif self._state == OskState.IDLE:
                remaining = 0.0

        return self.is_busy()

    def __len__(self) -> int:
        return len(self._key_queue) + len(self._action_queue) + (1 if self._current_action else 0)

    def __repr__(self) -> str:
        return (
            f"OskNavigator(cursor=({self._cursor_row}, {self._cursor_col}), "
            f"state={self._state.name}, busy={self.is_busy()})"
        )


# Alias for compatibility with alternate naming conventions
OskTyper = OskNavigator
