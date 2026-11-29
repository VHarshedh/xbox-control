# UI, Driver-Browser & Network Issues (`xbox-control` @ `0179449`)

This audit covers UI, Win32 driver-to-browser, and cloud-streaming network issues identified in `xbox-control` (commit `0179449`) that can break usability or stability in real-world Xbox Cloud Gaming (`xbox.com/play`) deployment.

## Summary Matrix

| ID | Category | Severity | Affected File(s) | Core Failure Mode |
| :--- | :--- | :--- | :--- | :--- |
| UI-01 | CLI / Startup UI | Critical | `main.py`, `input_hooks.py` | `--active` bypasses cursor centering; mouse aim is dead (`_center_pt = None`) |
| UI-02 | Browser / Hotkey | High | `input_hooks.py` | `F7` is unswallowed when inactive, triggering Chrome/Edge Caret Browsing popup |
| UI-03 | Win32 Hook Stability | High | `input_hooks.py` | Blocking Win32 calls inside `WH_KEYBOARD_LL` risk silent `LowLevelHooksTimeout` unhooking |
| UI-04 | Multi-Monitor / DPI | High | `input_hooks.py` | Mixed-DPI `SetCursorPos` vs. `WH_MOUSE_LL` coordinates cause phantom stick drift |
| UI-05 | Network / WebRTC | High | `main.py`, `profiles.py` | 250 Hz ViGEmBus updates vs. 60 Hz/30 FPS WebRTC frames drop short taps (`24 ms` hold) |
| UI-06 | Browser Gamepad API | Medium | `main.py` | `WAKEUP_STICK_VALUE = 1` falls below Chromium deadzone; idle `L3` poll leaks to non-browser apps |
| UI-07 | User Feedback / HUD | Medium | `main.py` | No on-screen HUD or tray indicator for capture, clutch, profile, or stick-swap state |
| UI-08 | Trackpad / Clutch UX | Medium | `input_hooks.py` | `WM_MOUSEHWHEEL` triggers weapon swaps; releasing `~` after focus shift re-clips cursor |

---

## Detailed Findings

### UI-01: `--active` Flag Leaves Mouse Capture Dead (`_center_pt = None`)
* **Location**: `main.py` (line 554), `input_hooks.py` (`_keyboard_ll_proc` lines 906–967)
* **Cause**: Launching with `python main.py --active` mutates `hooks._active = True` directly without invoking the activation routine that sets `_center_pt`, `_target_hwnd`, `_target_pid`, `_monitor_rc`, `SetCursorPos`, and `ClipCursor`.
* **Deployment Impact**: Every `WM_MOUSEMOVE` event checks `if self._center_pt is not None:` and silently drops all mouse movement (`dx = 0, dy = 0`) until the user toggles `F8` off and back on.
* **Fix**: Expose a public `hooks.activate()` method that encapsulates cursor centering, monitor clipping, and foreground HWND/PID capture, and call it from both `_keyboard_ll_proc` (`F8`) and `main.py` (`--active`).

### UI-02: `F7` Triggers Chrome/Edge "Turn on Caret Browsing?" Modal
* **Location**: `input_hooks.py` (lines 1013–1031)
* **Cause**: When `self._active` is `False`, `F7` queues `_wake_requested = True` and returns `CallNextHookEx(...)` instead of swallowing the key.
* **Deployment Impact**: In Chrome and Microsoft Edge on Windows, `F7` is the built-in shortcut for Caret Browsing. Pressing `F7` to dismiss Xbox Cloud Gaming's *"Connect a controller"* dialog pops up a competing browser modal that steals keyboard focus.
* **Fix**: Swallow `F7` (`return 1`) whenever a supported browser (`chrome.exe`, `msedge.exe`, `brave.exe`) is in the foreground, or remap manual wake to a browser-safe hotkey (e.g., `Ctrl+Alt+W` or `Pause`).

### UI-03: Silent Hook Eviction via Windows `LowLevelHooksTimeout`
* **Location**: `input_hooks.py` (lines 906–967, `is_healthy` lines 511–520)
* **Cause**: Inside the synchronous `WH_KEYBOARD_LL` callback, `F8` and `~` acquire `self._lock` and invoke multiple Win32 IPC calls (`GetForegroundWindow`, `GetWindowThreadProcessId`, `GetSystemMetrics`, `GetCursorPos`, `SetCursorPos`, `ClipCursor`). Under GPU/WebRTC load, exceeding Windows' `LowLevelHooksTimeout` (~300 ms) causes the OS to silently unlink the hook while `_kb_hook` remains non-zero.
* **Deployment Impact**: Capture appears stuck ON or permanently stops responding to `F8` without `hooks.is_healthy` ever returning `False`.
* **Fix**: Keep hook callbacks strictly O(1) (record flags/timestamps only) and offload `SetCursorPos`, `ClipCursor`, and foreground-window queries to the main loop or a dedicated worker; add a heartbeat/re-hook watchdog if no events arrive across active transitions.

### UI-04: Mixed-DPI Multi-Monitor Cursor Drift & `SetCursorPos` Mismatch
* **Location**: `input_hooks.py` (`_mouse_ll_proc` lines 1185–1193, `_get_screen_center` lines 313–347)
* **Cause**: `WM_MOUSEMOVE` computes `dx += x - cx` relative to `_center_pt` while swallowing the move (`return 1`). On mixed-DPI multi-monitor setups (e.g., 150% laptop panel + 100% external monitor), `SetCursorPos(cx, cy)` can land on a rounded logical pixel offset from `mouse.pt`, creating a constant non-zero delta on every hardware report.
* **Deployment Impact**: Continuous phantom camera spin or menu scrolling whenever capture is active.
* **Fix**: Migrate relative mouse delta collection from `WH_MOUSE_LL` screen coordinates to Win32 Raw Input (`WM_INPUT` / `RIDEV_INPUTSINK`) using `lLastX`/`lLastY` hardware deltas, keeping `WH_MOUSE_LL` solely to swallow pointer motion and buttons when active.

### UI-05: 250 Hz Driver Reports vs. WebRTC / 60 Hz Browser Frame Drops
* **Location**: `main.py` (lines 830–848), `profiles.py` (`MIN_BUTTON_HOLD_TICKS = 6`)
* **Cause**: `ViGEmBus` receives up to 250 reports/sec while Chromium's `navigator.getGamepads()` samples at `requestAnimationFrame` (~60 Hz) and Xbox Cloud Gaming streams over WebRTC DataChannels (60 Hz or 30 Hz under bandwidth throttling). A 6-tick hold (`24 ms`) can fall completely between two 30 FPS frames (`33.3 ms`) or get coalesced during WebRTC packet jitter.
* **Deployment Impact**: Missed button taps (`A`, `X`, D-Pad) in console menus and unnecessary USB/IPC report churn during EMA stick decay tails.
* **Fix**: Raise `MIN_BUTTON_HOLD_TICKS` to `10` (`40 ms`) for digital menu/action taps, quantize stick output deadband changes (< 32 units) before calling `gamepad.update()`, and add a configurable report-rate cap (e.g., 125 Hz default for cloud streaming, 250 Hz optional for local games).

### UI-06: Weak `WAKEUP_STICK_VALUE = 1` & Unscoped Idle `L3` Keep-Alive
* **Location**: `main.py` (lines 70, 703–737)
* **Cause**: (1) `WAKEUP_STICK_VALUE = 1` (0.003% deflection) is far below Chromium's Gamepad API axis noise threshold and never wakes a dormant browser gamepad slot on its own. (2) While inactive, `main.py` pulses `L3` every `2.0s` regardless of which window is focused, blocking the idle loop for `40 ms` via `time.sleep(0.040)`.
* **Deployment Impact**: Delays `F8` response by up to `50 ms`, fires unwanted `L3` clicks into non-browser apps (Steam, local games, Xbox Game Bar), and still fails to clear *"Connect a controller"* reliably during ad playback.
* **Fix**: Only emit idle keep-alive pulses when a whitelisted browser/Xbox window is in the foreground, make the `40 ms` pulse non-blocking (tick-driven state machine instead of `time.sleep(0.040)`), and pulse `L3` cleanly only on browser focus or manual wake.

### UI-07: Zero In-Stream Visual Status Feedback (No HUD / System Tray)
* **Location**: `main.py` (stdout-only status prints)
* **Cause**: Mode changes (`[ON]`, `[OFF]`, `[PROFILE]`, `[STICK]`) only print to the terminal console.
* **Deployment Impact**: In fullscreen Chrome (`F11`), users cannot tell whether capture is ON, whether `~` Clutch is stuck, or which profile/stick mode is active without `Alt+Tab`bing—which auto-deactivates capture.
* **Fix**: Add a lightweight, click-through (`WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_NOACTIVATE`) corner status pill and Windows system-tray icon showing active state, profile name, and clutch indicator.

### UI-08: Trackpad Horizontal Scroll Leakage & Clutch Focus-Shift Re-Clip
* **Location**: `input_hooks.py` (lines 1082–1093, 1244)
* **Cause**: (1) `WM_MOUSEHWHEEL` is summed into `_wheel_delta`, so two-finger horizontal trackpad gestures trigger weapon switches or bumpers. (2) Releasing `~` (`VK_OEM_3`) unconditionally calls `SetCursorPos` and `ClipCursor` without verifying that the target browser window still holds foreground focus.
* **Deployment Impact**: Accidental input bursts on laptops and cursor trapped on the wrong window if the user clicks a popup or taskbar item while holding `~`.
* **Fix**: Ignore `WM_MOUSEHWHEEL` in `_mouse_ll_proc` (or bind it separately), and check foreground window identity on `~` key-up before re-centering or re-clipping the cursor.
