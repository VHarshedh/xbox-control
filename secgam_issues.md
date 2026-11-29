# Security, Deployment & Gaming Issues (`xbox-control` @ `0179449`)

This audit covers security vulnerabilities, kernel-driver deployment risks, anti-cheat exposure, and gameplay input-fidelity defects in `xbox-control` (commit `0179449`).

## Summary Matrix

| ID | Category | Severity | Affected File(s) | Core Failure Mode |
| :--- | :--- | :--- | :--- | :--- |
| SEC-01 | Security (`CWE-426`) | High | `input_hooks.py` | `shcore.dll` fallback trusts `SystemRoot` env var (DLL hijacking vector) |
| SEC-02 | Reliability / Security | High | `vgamepad_compat.py` | Monkey-patch swallows real ViGEmBus connection failures and returns `VIGEM_ERROR_NONE` |
| SEC-03 | Anti-Cheat & Scope | High | `input_hooks.py`, `main.py` | Global hook has no process allowlist; risks bans in local PC games with kernel anti-cheat |
| SEC-04 | Privacy / Elevation | Medium | `main.py`, `driver_check.py` | No guard against running mapper elevated (intercepts UIPI-protected admin/password windows) |
| SEC-05 | Driver Supply Chain | Medium | `driver_check.py`, `README.md` | [ViGEmBus](https://github.com/nefarius/ViGEmBus/releases) is officially EOL/archived; no version/hash/HVCI check |
| GAM-01 | RTS / Menu Input | High | `main.py` | 1-pixel mouse twitch in `rts_menu` yanks WASD off Left Stick onto Right Stick |
| GAM-02 | FPS / Precision Aim | High | `input_hooks.py`, `stick_mapper.py` | `WH_MOUSE_LL` inherits Windows pointer acceleration; no Raw Input (`WM_INPUT`) |
| GAM-03 | Racing / Analog | Medium | `profiles.py` | Triggers (`LT`/`RT`) are strictly binary (`0`/`255`); no smooth ramp or half-trigger modifier |
| GAM-04 | Multi-Controller | Medium | `main.py` | XInput Slot 0 occupation only logs a warning; `xbox.com/play` ignores Slot 1+ |
| GAM-05 | Deployment / Packaging | Medium | `main.py`, `pyproject.toml` | Hardcoded `Path(__file__).parent / "profiles"`, no CLI entry point, `vgamepad>=0.2.0` pin risk |

---

## Security & Deployment Findings

### SEC-01: Untrusted `SystemRoot` DLL Search Fallback (`CWE-426`)
* **Location**: `input_hooks.py` (`_enable_per_monitor_dpi_awareness`, lines 366–371)
* **Cause**: While `driver_check.py` and `stick_mapper.py` were hardened to resolve `System32` via `kernel32.GetSystemDirectoryW()`, `input_hooks.py` still falls back to `Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "shcore.dll"`.
* **Impact**: If an attacker or misconfigured launcher poisons `SystemRoot` and `winmode=0x00000800` fails, arbitrary `shcore.dll` execution occurs.
* **Fix**: Reuse a shared `_get_system_directory()` helper backed by `GetSystemDirectoryW` and enforce `LOAD_LIBRARY_SEARCH_SYSTEM32` (`0x00000800`).

### SEC-02: `vgamepad_compat.py` Masks Real ViGEmBus Failures in Production
* **Location**: `vgamepad_compat.py` (lines 59–69)
* **Cause**: `setup_vgamepad_safe_import()` executes unconditionally on import—even in normal production runs—and wraps `vigem_connect` to catch `Exception` and unconditionally return `VIGEM_ERROR_NONE`.
* **Impact**: If ViGEmBus fails to connect at runtime (service crashed, driver blocked by Windows Memory Integrity/HVCI, or permission error), `vgamepad` silently treats the broken handle as connected, causing cryptic downstream crashes or dead inputs.
* **Fix**: Gate `vgamepad_compat.py` strictly behind `is_headless_ci()` (or an explicit `--ci` flag) so real production deployments fail fast with a clear diagnostic when `vigem_connect` fails.

### SEC-03: Anti-Cheat Ban Exposure from Unscoped Global Hooks
* **Location**: `input_hooks.py`, `main.py`
* **Cause**: `WH_KEYBOARD_LL` + `WH_MOUSE_LL` with event swallowing (`return 1`) + `ViGEmBus` virtual controller injection runs globally across *every* foreground process.
* **Impact**: Kernel anti-cheats (Vanguard, BattlEye, Easy Anti-Cheat, Ricochet) actively scan for `ViGEmBus` + low-level mouse-to-stick hooks. Leaving `xbox-control` running while opening a local PC competitive game can trigger kicks or account bans.
* **Fix**: Add a configurable **target process allowlist** (defaulting to `chrome.exe`, `msedge.exe`, `brave.exe`, `firefox.exe`, `xboxpcapp.exe`) so capture can only activate—and stays automatically deactivated—outside approved cloud-streaming/target apps, plus an optional `--allow-any-window` flag with an explicit warning.

### SEC-04: Running Input Hooks Elevated & Password-Field Exposure
* **Location**: `main.py`, `driver_check.py`
* **Cause**: `driver_check.py --elevate` encourages UAC elevation, and users often run `python main.py` from the same elevated terminal. An elevated `WH_KEYBOARD_LL` hook bypasses UIPI isolation and can intercept input destined for admin consoles or credential prompts.
* **Impact**: Unnecessary privilege surface and risk of swallowing keystrokes in elevated security dialogs.
* **Fix**: Detect `is_admin()` on `main.py` startup, print a clear security warning (or refuse capture on elevated windows), and keep service management (`driver_check.py`) strictly separate from the unprivileged `main.py` runtime.

### SEC-05: ViGEmBus EOL Status & Deployment Packaging Gaps
* **Location**: `driver_check.py`, `main.py` (line 459), `pyproject.toml`, `requirements.txt`
* **Cause**:
  1. [ViGEmBus](https://github.com/nefarius/ViGEmBus/releases) is officially retired/EOL; on Windows 11 24H2+ with Kernel-mode Hardware-enforced Stack Protection / HVCI, outdated ViGEmBus versions (`< 1.22.0`) can fail to load.
  2. `main.py` loads profiles via `Path(__file__).parent / "profiles"`, which fails when frozen into a standalone executable (PyInstaller/Nuitka) or installed as a wheel.
  3. `pyproject.toml` has no `[project.scripts]` entry point (`xbox-control = "main:main"`), and `requirements.txt` pins `vgamepad>=0.2.0,<0.3.0` (verify exact PyPI wheel availability vs. `0.1.0` sdist).
* **Fix**: Validate ViGEmBus driver binary version (`>= 1.22.0`) in `driver_check.py`, resolve `profiles_dir` using `sys._MEIPASS` / `importlib.resources` fallback, and add `[project.scripts]` in `pyproject.toml`.

---

## Gaming & Input-Fidelity Findings

### GAM-01: `rts_menu` Mouse Twitch Yanks WASD onto Right Stick
* **Location**: `main.py` (lines 799–810)
* **Cause**: In `effective_mouse_stick == "left"` mode, when `stick_mx != 0 or stick_my != 0`, the `else:` branch routes mouse to `left_joystick` and **suddenly diverts WASD to `right_joystick`**.
* **Impact**: In *Age of Empires IV* menus or RTS gameplay, brushing a laptop touchpad or moving the mouse by 1 pixel causes WASD to stop navigating menus and instead zoom/rotate the camera on the Right Stick.
* **Fix**: Make the merge unconditional when `effective_mouse_stick == "left"` (or add a dedicated `"menu_merge"` / `"rts_pan"` flag in `stick_config` so WASD + mouse cleanly blend on Left Stick without jumping to Right Stick on micro-jitter).

### GAM-02: Mouse Acceleration & Pointer Ballistics Distortion
* **Location**: `input_hooks.py` (`WM_MOUSEMOVE`), `stick_mapper.py`
* **Cause**: `WH_MOUSE_LL` receives post-acceleration screen coordinates affected by Windows "Enhance Pointer Precision" and desktop pointer speed settings.
* **Impact**: Inconsistent turn rates in FPS titles (*Halo Infinite*, *Call of Duty*, *Apex*) and uneven reticle movement in RTS games.
* **Fix**: Feed `stick_mapper.py` from Win32 Raw Input (`WM_INPUT`) hardware deltas (`lLastX`, `lLastY`), add live sensitivity hotkeys (`Ctrl+Up`/`Ctrl+Down`), and support per-profile deadzone/curve presets.

### GAM-03: Binary Triggers & Lack of Xbox OSK Typing Support
* **Location**: `profiles.py` (`apply_buttons`, lines 494–502)
* **Cause**: `LT` and `RT` snap immediately between `0` and `255`, and there is no virtual On-Screen Keyboard (OSK) helper for games that forbid native keyboard typing in lobbies/sign-ins.
* **Impact**: Racing titles (*Forza Horizon*) suffer instant wheelspin/braking lockup; naming lobbies or searching multiplayer games inside cloud console titles requires tedious manual D-Pad clicking.
* **Fix**: Add optional analog trigger ramp-rate / half-press modifier (`walk_key` -> 50% trigger) in `profiles.py` and an optional `F6` OSK auto-typer macro module for QWERTY Xbox console keyboards.

### GAM-04: XInput Slot 0 Ghost Allocation Not Recovered
* **Location**: `main.py` (lines 511–526)
* **Cause**: `_on_vigem_notification` logs a warning when `led_number > 0`, but takes no remediation action.
* **Impact**: `xbox.com/play` binds exclusively to Player 1 (`Slot 0`); if a Bluetooth controller or residual virtual pad holds Slot 0, the user's inputs appear completely broken.
* **Fix**: Surface a prominent startup/HUD alert listing occupied XInput slots (via `XInputGetState` polling) and offer a clean retry/re-plug helper once the conflicting device is disconnected.
