"""High-level Mortal Kombat 1 (Google Chrome / Xbox Cloud Gaming / Shooter mode) simulation.

Runs the full `main.py` -> `InputHookManager` -> `Profile` -> `RecordingVX360Gamepad`
pipeline across a realistic Mortal Kombat 1 cloud session in Shooter mode, then
replays and verifies the resulting controller report stream inside a real
headless Google Chrome browser (`chrome.exe --headless=new`) over CDP with a
60 Hz requestAnimationFrame + 30 Hz WebRTC Gamepad API consumer.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import vgamepad_compat  # noqa: F401  # isort: skip
import vgamepad as vg

import input_hooks
import main as main_mod
from sim.consumer import GamepadFrame, GamepadRecorderPool, WebRTCGamepadConsumer
from sim.virtual_env import HeadlessWin32Environment, SimulationStop, VirtualClock

# Virtual key constants for MK1 Shooter simulation
VK_W = ord("W")
VK_A = ord("A")
VK_S = ord("S")
VK_D = ord("D")
VK_R = ord("R")  # X (Front Punch)
VK_E = ord("E")  # Y (Back Punch)
VK_C = ord("C")  # B (Back Kick)
VK_F = ord("F")  # R3 (Right Stick Click)
VK_Q = ord("Q")  # LB (Throw)
VK_G = ord("G")  # RB (Kameo Assist)
VK_X = ord("X")  # X (Front Punch alt)
VK_1 = ord("1")  # DPAD_UP
VK_2 = ord("2")  # DPAD_RIGHT
VK_3 = ord("3")  # DPAD_DOWN
VK_4 = ord("4")  # DPAD_LEFT
VK_LEFT = 0x25
VK_RIGHT = 0x27
VK_M = ord("M")
VK_K = ord("K")


@dataclass
class MK1InvariantViolation:
    """Recorded failure from the MK1 Chrome cloud simulation."""

    scenario: str
    severity: str
    title: str
    detail: str
    virtual_time: float | None = None


@dataclass
class MK1SimulationReport:
    """Aggregate report from running the MK1 script + headless Chrome simulation."""

    name: str
    report_hz: int
    virtual_duration_sec: float
    wall_duration_sec: float
    committed_frames: int
    chrome_browser_version: str | None
    chrome_results: dict[str, Any] = field(default_factory=dict)
    violations: list[MK1InvariantViolation] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return len(self.violations) == 0


# ── Local Xbox Cloud Gaming + Mortal Kombat 1 Test Page ──────────────────────

MK1_CLOUD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Xbox Cloud Gaming</title>
  <style>
    body { margin: 0; background: #101418; color: #e5e7eb; font-family: system-ui, sans-serif; }
    #hud { padding: 16px; }
    #popup-btn { padding: 8px 14px; background: #2563eb; color: #fff; border: 0; border-radius: 6px; }
  </style>
</head>
<body>
  <div id="hud">
    <h1 id="title">Xbox Cloud Gaming - Mortal Kombat 1</h1>
    <button id="popup-btn" type="button">Allow Microphone / Chrome Popup</button>
    <pre id="state"></pre>
  </div>
  <script>
    (function () {
      const btn = document.getElementById("popup-btn");
      window.__mk1Dom = {
        popupClicks: 0,
        leakedKeys: [],
        fullscreenToggles: 0,
        controllerOverlayDismissed: false,
      };
      btn.addEventListener("click", function () {
        window.__mk1Dom.popupClicks += 1;
      });
      window.addEventListener("keydown", function (e) {
        window.__mk1Dom.leakedKeys.push(e.key || e.code || String(e.keyCode));
      });

      const makeButton = (pressed, value) => ({
        pressed: !!pressed,
        touched: !!pressed || (value > 0),
        value: typeof value === "number" ? value : (pressed ? 1.0 : 0.0),
      });

      const zeroPad = () => ({
        id: "Xbox 360 Controller (XInput STANDARD GAMEPAD)",
        index: 0,
        connected: true,
        timestamp: performance.now(),
        mapping: "standard",
        axes: [0, 0, 0, 0],
        buttons: Array.from({ length: 17 }, () => makeButton(false, 0)),
      });

      window.__virtualGamepad = zeroPad();
      navigator.getGamepads = function () {
        return [window.__virtualGamepad, null, null, null];
      };

      // Convert raw XUSB frame into W3C Standard Gamepad object
      window.__setFrame = function (f) {
        const b = f.buttons | 0;
        const ltVal = Math.max(0, Math.min(1, (f.lt || 0) / 255.0));
        const rtVal = Math.max(0, Math.min(1, (f.rt || 0) / 255.0));
        const normPos = (v) => (v < 0 ? v / 32768.0 : v / 32767.0);
        // W3C Gamepad API Y axis: up is -1.0, down is +1.0 (inverted vs XInput)
        window.__virtualGamepad = {
          id: "Xbox 360 Controller (XInput STANDARD GAMEPAD)",
          index: 0,
          connected: true,
          timestamp: (f.time || 0) * 1000.0,
          mapping: "standard",
          axes: [
            normPos(f.lx || 0),
            -normPos(f.ly || 0),
            normPos(f.rx || 0),
            -normPos(f.ry || 0),
          ],
          buttons: [
            makeButton(b & 0x1000),              // 0: A
            makeButton(b & 0x2000),              // 1: B
            makeButton(b & 0x4000),              // 2: X
            makeButton(b & 0x8000),              // 3: Y
            makeButton(b & 0x0100),              // 4: LB
            makeButton(b & 0x0200),              // 5: RB
            makeButton(ltVal > 0.1, ltVal),      // 6: LT
            makeButton(rtVal > 0.1, rtVal),      // 7: RT
            makeButton(b & 0x0020),              // 8: Back
            makeButton(b & 0x0010),              // 9: Start
            makeButton(b & 0x0040),              // 10: L3
            makeButton(b & 0x0080),              // 11: R3
            makeButton(b & 0x0001),              // 12: DPad Up
            makeButton(b & 0x0002),              // 13: DPad Down
            makeButton(b & 0x0004),              // 14: DPad Left
            makeButton(b & 0x0008),              // 15: DPad Right
            makeButton(b & 0x0400),              // 16: Guide
          ],
        };
      };

      // Evaluate MK1 game state inside Chrome by sampling navigator.getGamepads()[0]
      window.__evaluateMK1Stream = function (frames, sampleHz, windows) {
        const dt = 1.0 / sampleHz;
        const times = frames.map((f) => f.time);
        const stateAt = (t) => {
          let lo = 0, hi = times.length - 1, idx = -1;
          while (lo <= hi) {
            const mid = (lo + hi) >> 1;
            if (times[mid] <= t + 1e-9) { idx = mid; lo = mid + 1; }
            else { hi = mid - 1; }
          }
          if (idx < 0) return { time: t, lx: 0, ly: 0, rx: 0, ry: 0, lt: 0, rt: 0, buttons: 0 };
          return frames[idx];
        };

        const sampleWindow = (tStart, tEnd) => {
          const out = [];
          for (let t = tStart; t <= tEnd + 1e-9; t += dt) {
            window.__setFrame(stateAt(t));
            const gp = navigator.getGamepads()[0];
            out.push({
              t,
              axes: gp.axes.slice(),
              pressed: gp.buttons.map((b) => b.pressed),
              values: gp.buttons.map((b) => b.value),
            });
          }
          return out;
        };

        const countPulses = (samples, btnIdx) => {
          let count = 0, prev = false;
          for (const s of samples) {
            const cur = s.pressed[btnIdx];
            if (cur && !prev) count += 1;
            prev = cur;
          }
          return count;
        };

        const extractSeq = (samples, btnIndices) => {
          const seq = [];
          const prev = new Array(btnIndices.length).fill(false);
          for (const s of samples) {
            for (let i = 0; i < btnIndices.length; i++) {
              const bi = btnIndices[i];
              const cur = s.pressed[bi];
              if (cur && !prev[i]) seq.push({ btn: bi, t: s.t });
              prev[i] = cur;
            }
          }
          return seq;
        };

        // 1. F7 wake L3 + A
        const wakeSamples = sampleWindow(windows.wake[0], windows.wake[1]);
        const wakeDetected = wakeSamples.some((s) => s.pressed[10] && s.pressed[0]);
        window.__mk1Dom.controllerOverlayDismissed = wakeDetected;

        // 2. EULA / Terms accept (DPad Down + A)
        const eulaSamples = sampleWindow(windows.eula[0], windows.eula[1]);
        const eulaScrolled = countPulses(eulaSamples, 13) >= 1;
        const eulaAccepted = countPulses(eulaSamples, 0) >= 1;

        // 3. 3-hit Kombo X, X, Y (btn 2, 2, 3) & R3 x3 (btn 11)
        const komboSamples = sampleWindow(windows.komboXY[0], windows.komboXY[1]);
        const komboSeq = extractSeq(komboSamples, [2, 3]).map((e) => e.btn);
        const r3Samples = sampleWindow(windows.r3Triple[0], windows.r3Triple[1]);
        const r3Count = countPulses(r3Samples, 11);

        // 4. D-Pad Dash -> -> (btn 15 x2) & <- <- (btn 14 x2)
        const dashFwdSamples = sampleWindow(windows.dashFwd[0], windows.dashFwd[1]);
        const dashFwdCount = countPulses(dashFwdSamples, 15);
        const dashBackSamples = sampleWindow(windows.dashBack[0], windows.dashBack[1]);
        const dashBackCount = countPulses(dashBackSamples, 14);

        // 5. Special Move Back-Forward + X (btn 14 -> btn 15 -> btn 2) & SOCD conflict check
        const bfSamples = sampleWindow(windows.specialBF[0], windows.specialBF[1]);
        const bfSocdOverlap = bfSamples.some((s) => s.pressed[14] && s.pressed[15]);
        const bfSeq = extractSeq(bfSamples, [14, 15, 2]).map((e) => e.btn);

        // 6. Special Move Down-Up (btn 13 -> btn 12) & SOCD conflict check
        const duSamples = sampleWindow(windows.specialDU[0], windows.specialDU[1]);
        const duSocdOverlap = duSamples.some((s) => s.pressed[13] && s.pressed[12]);
        const duSeq = extractSeq(duSamples, [13, 12]).map((e) => e.btn);

        // 7. Fatal Blow (LT + RT simultaneous: btn 6 && btn 7)
        const fbSamples = sampleWindow(windows.fatalBlow[0], windows.fatalBlow[1]);
        const fatalBlowOk = fbSamples.some((s) => s.pressed[6] && s.pressed[7]);

        // 8. Up-Block (RT + DPad Up: btn 7 && btn 12)
        const ubSamples = sampleWindow(windows.upBlock[0], windows.upBlock[1]);
        const upBlockOk = ubSamples.some((s) => s.pressed[7] && s.pressed[12]);

        // 9. Throw (LB: btn 4) & Kameo (RB: btn 5)
        const tkSamples = sampleWindow(windows.throwKameo[0], windows.throwKameo[1]);
        const throwCount = countPulses(tkSamples, 4);
        const kameoCount = countPulses(tkSamples, 5);

        // 10. Scroll wheel Y pulses (btn 3)
        const wheelSamples = sampleWindow(windows.wheelY[0], windows.wheelY[1]);
        const wheelYCount = countPulses(wheelSamples, 3);

        // 11. Rapid RT double-tap (btn 7 x2) & active F7 wake (btn 10 && btn 0)
        const rtDoubleSamples = sampleWindow(windows.rtDouble[0], windows.rtDouble[1]);
        const rtDoubleCount = countPulses(rtDoubleSamples, 7);
        const f7ActiveSamples = sampleWindow(windows.f7Active[0], windows.f7Active[1]);
        const f7ActiveOk = f7ActiveSamples.some((s) => s.pressed[10] && s.pressed[0]);

        // 12. Physical finger-roll SOCD on DPad Left/Right
        const rollSocdSamples = sampleWindow(windows.rollSocd[0], windows.rollSocd[1]);
        const rollSocdOverlap = rollSocdSamples.some((s) => s.pressed[14] && s.pressed[15]);

        // 13. Idle neutral after Alt+Tab / end
        const idleSamples = sampleWindow(windows.idleEnd[0], windows.idleEnd[1]);
        const idleClean = idleSamples.every((s) =>
          s.pressed.every((p) => !p) && s.axes.every((a) => Math.abs(a) < 1e-4)
        );

        return {
          sampleHz,
          wakeDetected,
          eulaScrolled,
          eulaAccepted,
          komboSeq,
          r3Count,
          dashFwdCount,
          dashBackCount,
          bfSocdOverlap,
          bfSeq,
          duSocdOverlap,
          duSeq,
          fatalBlowOk,
          upBlockOk,
          throwCount,
          kameoCount,
          wheelYCount,
          rtDoubleCount,
          f7ActiveOk,
          rollSocdOverlap,
          idleClean,
        };
      };

      // Live requestAnimationFrame loop verifying Chrome rAF Gamepad API reactivity
      window.__rafSamples = 0;
      function tickRaf() {
        const gp = navigator.getGamepads()[0];
        if (gp && gp.connected) window.__rafSamples += 1;
        if (window.__rafSamples < 10) requestAnimationFrame(tickRaf);
      }
      requestAnimationFrame(tickRaf);
    })();
  </script>
</body>
</html>
"""


class _MinimalCDPClient:
    """Minimal pure-stdlib Chrome DevTools Protocol WebSocket client (RFC 6455)."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        m = re.match(r"^ws://([^:/]+):(\d+)(/.*)$", ws_url)
        if not m:
            raise ValueError(f"Unsupported CDP WebSocket URL: {ws_url}")
        host, port_str, path = m.group(1), m.group(2), m.group(3)
        self._sock = socket.create_connection((host, int(port_str)), timeout=timeout)
        self._sock.settimeout(timeout)
        self._msg_id = 0
        self._recv_buf = bytearray()
        self._handshake(host, int(port_str), path)

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)
        while b"\r\n\r\n" not in self._recv_buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake closed prematurely")
            self._recv_buf.extend(chunk)
        hdr_end = self._recv_buf.index(b"\r\n\r\n") + 4
        hdr = bytes(self._recv_buf[:hdr_end]).decode("latin1")
        del self._recv_buf[:hdr_end]
        if " 101 " not in hdr.splitlines()[0]:
            raise ConnectionError(f"CDP WebSocket upgrade failed: {hdr.splitlines()[0]}")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected_accept not in hdr:
            raise ConnectionError("Invalid Sec-WebSocket-Accept from Chrome CDP")

    def _read_exact(self, n: int) -> bytes:
        while len(self._recv_buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._recv_buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket closed while reading frame")
            self._recv_buf.extend(chunk)
        out = bytes(self._recv_buf[:n])
        del self._recv_buf[:n]
        return out

    def _send_frame(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x81])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> tuple[int, bytes]:
        fragments: list[bytes] = []
        first_opcode = 0
        while True:
            b1, b2 = self._read_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            if opcode != 0:
                first_opcode = opcode
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
            if opcode == 0x8:  # close
                return opcode, payload
            if opcode == 0x9:  # ping -> pong
                pong = bytearray([0x8A, 0x80 | 0]) + os.urandom(4)
                self._sock.sendall(bytes(pong))
                continue
            fragments.append(payload)
            if fin:
                return first_opcode, b"".join(fragments)

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._msg_id += 1
        req_id = self._msg_id
        self._send_frame(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            opcode, data = self._recv_frame()
            if opcode == 0x8:
                raise ConnectionError("Chrome CDP closed connection")
            msg = json.loads(data.decode("utf-8"))
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return dict(msg.get("result", {}))

    def eval_js(self, expression: str) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.close()


def find_chrome_executable() -> str | None:
    """Locate Google Chrome (or Edge fallback) on Windows or PATH."""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("chrome") or "",
        shutil.which("google-chrome") or "",
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return str(Path(cand))
    return None


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = MK1_CLOUD_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _run_chrome_verification(
    frames: list[GamepadFrame],
    windows: dict[str, tuple[float, float]],
) -> tuple[str | None, dict[str, Any]]:
    """Launch real headless Google Chrome and verify MK1 streams at 30 Hz & 60 Hz."""
    chrome_exe = find_chrome_executable()
    if chrome_exe is None:
        return None, {"skipped": "Google Chrome binary not found"}

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    cdp_port = 0
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        cdp_port = int(s.getsockname()[1])

    user_dir = tempfile.mkdtemp(prefix="mk1_chrome_")
    proc = subprocess.Popen(
        [
            chrome_exe,
            "--headless=new",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            f"http://127.0.0.1:{port}/play/mortal-kombat-1",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    cdp: _MinimalCDPClient | None = None
    try:
        version_info: dict[str, Any] = {}
        page_ws: str | None = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                ver_raw = urllib.request.urlopen(
                    f"http://127.0.0.1:{cdp_port}/json/version", timeout=1.0
                ).read()
                version_info = json.loads(ver_raw.decode("utf-8"))
                targets_raw = urllib.request.urlopen(
                    f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.0
                ).read()
                targets = json.loads(targets_raw.decode("utf-8"))
                for tgt in targets:
                    if tgt.get("type") == "page" and tgt.get("webSocketDebuggerUrl"):
                        page_ws = str(tgt["webSocketDebuggerUrl"])
                        break
                if page_ws:
                    break
            except Exception:
                time.sleep(0.1)

        if not page_ws:
            raise RuntimeError("Headless Chrome CDP page target did not become ready")

        cdp = _MinimalCDPClient(page_ws, timeout=10.0)
        cdp.call("Runtime.enable")
        cdp.call("Page.enable")

        # Wait for page script to initialize
        for _ in range(50):
            ready = cdp.eval_js("typeof window.__evaluateMK1Stream === 'function'")
            if ready:
                break
            time.sleep(0.05)

        # Update document.title dynamically like Xbox Cloud Gaming
        cdp.eval_js("document.title = 'Play Mortal Kombat 1 | Xbox Cloud Gaming';")

        # Verify real Chrome DOM click works when uncaptured / clutch (CDP Input.dispatchMouseEvent)
        btn_rect = cdp.eval_js(
            "(() => { const r = document.getElementById('popup-btn').getBoundingClientRect();"
            " return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()"
        )
        for evt_type in ("mousePressed", "mouseReleased"):
            cdp.call(
                "Input.dispatchMouseEvent",
                {
                    "type": evt_type,
                    "x": btn_rect["x"],
                    "y": btn_rect["y"],
                    "button": "left",
                    "clickCount": 1,
                },
            )
        popup_clicks = cdp.eval_js("window.__mk1Dom.popupClicks")

        # Serialize frames and run Chrome V8 evaluation at both 30 Hz and 60 Hz
        frame_dicts = [dataclasses.asdict(f) for f in frames]
        payload_js = json.dumps(frame_dicts)
        win_js = json.dumps(windows)
        eval_30 = cdp.eval_js(f"window.__evaluateMK1Stream({payload_js}, 30, {win_js})")
        eval_60 = cdp.eval_js(f"window.__evaluateMK1Stream({payload_js}, 60, {win_js})")
        raf_count = cdp.eval_js("window.__rafSamples")
        dom_state = cdp.eval_js("window.__mk1Dom")

        return str(version_info.get("Browser", "Chrome")), {
            "hz30": eval_30,
            "hz60": eval_60,
            "popup_clicks": popup_clicks,
            "raf_samples": raf_count,
            "dom_state": dom_state,
        }
    finally:
        if cdp is not None:
            cdp.close()
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        server.shutdown()
        server.server_close()
        shutil.rmtree(user_dir, ignore_errors=True)


def run_mk1_chrome_simulation(
    *,
    report_hz: int = 125,
    use_real_chrome: bool = True,
) -> MK1SimulationReport:
    """Run an end-to-end Mortal Kombat 1 simulation in Chrome cloud using Shooter mode."""
    name = f"MK1 Cloud Chrome (Shooter, {report_hz}Hz)"
    violations: list[MK1InvariantViolation] = []
    notes: list[str] = []

    clock = VirtualClock(max_wall_seconds=20.0)
    env = HeadlessWin32Environment(clock, raw_input_enabled=True)
    pool = GamepadRecorderPool(clock)
    wall_t0 = time.perf_counter()

    # Launch Chrome on Xbox Cloud Gaming dashboard, then open Mortal Kombat 1
    env.set_foreground(
        hwnd=0x9000,
        pid=2000,
        exe_name="chrome.exe",
        title="Xbox Cloud Gaming - Google Chrome",
    )

    t0 = clock.monotonic()
    t_f7_wake = t0 + 0.5
    t_f8_on = t0 + 1.0
    t_eula = t0 + 1.5
    t_kombo_xy = t0 + 2.5       # X, X, Y (R, R, E) realistic fast 3-hit kombo
    t_r3_triple = t0 + 3.5      # R3 x3 (F, F, F) fast 3-hit combo / execute taps
    t_dash_fwd = t0 + 4.5       # D-Pad Dash Forward ->, -> (VK_RIGHT x2)
    t_dash_back = t0 + 5.2      # D-Pad Backdash <-, <- (VK_4 x2)
    t_special_bf = t0 + 6.0     # Back-Forward Special <-, -> + X (VK_LEFT -> VK_RIGHT + VK_R)
    t_special_du = t0 + 6.8     # Down-Up Special/Tele (VK_DOWN -> VK_UP)
    t_fatal_blow = t0 + 7.5     # Fatal Blow LT + RT (Right Click + Left Click)
    t_up_block = t0 + 8.2       # Up-Block RT + DPad Up (Left Click + VK_1)
    t_throw_kameo = t0 + 9.0    # Throw (Q / X2) & Kameo (G / X1)
    t_wheel_y = t0 + 9.8        # Wheel Up 2 notches -> Y, Y
    t_rt_double = t0 + 10.6     # Rapid RT double-tap (Left Click x2) for Amplify/Cancel
    t_roll_socd = t0 + 11.3     # Physical finger-roll overlap Left -> Right (must not send L+R)
    t_f7_active = t0 + 12.012   # Off-phase F7 explicit wake while active (must emit L3+A for >=40ms)
    t_f10_swap = t0 + 12.7      # F10 stick swap during active mouse motion (must reset stale stick)
    t_f11_full = t0 + 13.4      # Chrome F11 fullscreen HWND transition
    t_clutch = t0 + 13.8        # ~ Momentary clutch to click Chrome popup
    t_osk = t0 + 14.5           # F6 OSK type "mk" + Enter
    t_alt_tab = t0 + 17.0       # Hold RT + D then Alt+Tab -> must release cleanly
    t_end = t0 + 18.0

    # 1. Chrome switches to MK1 stream, F7 wake, F8 Shooter capture ON
    clock.schedule_at(
        t0 + 0.3,
        lambda: env.set_foreground(
            hwnd=0x9000,
            pid=2000,
            exe_name="chrome.exe",
            title="Play Mortal Kombat 1 | Xbox Cloud Gaming - Google Chrome",
        ),
    )
    clock.schedule_at(t_f7_wake, lambda: env.tap_key(input_hooks.VK_F7, hold_sec=0.04))
    clock.schedule_at(t_f8_on, lambda: env.tap_key(input_hooks.VK_F8, hold_sec=0.04))

    # 2. EULA / Terms accept in Shooter mode: DPad Down (3), then A (Space)
    clock.schedule_at(t_eula + 0.05, lambda: env.tap_key(VK_3, hold_sec=0.045))
    clock.schedule_at(t_eula + 0.25, lambda: env.tap_key(input_hooks.VK_SPACE, hold_sec=0.045))

    # 3. 3-hit Kombo X, X, Y (R -> R -> E) at realistic 32ms press + 32ms gap (64ms spacing)
    clock.schedule_at(t_kombo_xy + 0.00, lambda: env.tap_key(VK_R, hold_sec=0.032))
    clock.schedule_at(t_kombo_xy + 0.064, lambda: env.tap_key(VK_R, hold_sec=0.032))
    clock.schedule_at(t_kombo_xy + 0.140, lambda: env.tap_key(VK_E, hold_sec=0.032))

    # 4. Rapid triple F (R3 x3): 30ms press + 34ms gap (64ms spacing)
    clock.schedule_at(t_r3_triple + 0.00, lambda: env.tap_key(VK_F, hold_sec=0.030))
    clock.schedule_at(t_r3_triple + 0.064, lambda: env.tap_key(VK_F, hold_sec=0.030))
    clock.schedule_at(t_r3_triple + 0.128, lambda: env.tap_key(VK_F, hold_sec=0.030))

    # 5. D-Pad Dash Forward (->, ->) and Backdash (<-, <-)
    clock.schedule_at(t_dash_fwd + 0.00, lambda: env.tap_key(VK_RIGHT, hold_sec=0.032))
    clock.schedule_at(t_dash_fwd + 0.064, lambda: env.tap_key(VK_RIGHT, hold_sec=0.040))

    clock.schedule_at(t_dash_back + 0.00, lambda: env.tap_key(VK_4, hold_sec=0.032))
    clock.schedule_at(t_dash_back + 0.064, lambda: env.tap_key(VK_4, hold_sec=0.040))

    # 6. Back-Forward Special (<-, -> + X) & Down-Up (↓, ↑) with fast 40ms reversal
    clock.schedule_at(t_special_bf + 0.00, lambda: env.tap_key(VK_LEFT, hold_sec=0.032))
    clock.schedule_at(t_special_bf + 0.048, lambda: env.tap_key(VK_RIGHT, hold_sec=0.048))
    clock.schedule_at(t_special_bf + 0.110, lambda: env.tap_key(VK_R, hold_sec=0.048))

    clock.schedule_at(t_special_du + 0.00, lambda: env.tap_key(input_hooks.VK_DOWN, hold_sec=0.032))
    clock.schedule_at(t_special_du + 0.048, lambda: env.tap_key(input_hooks.VK_UP, hold_sec=0.048))

    # 7. Fatal Blow (LT + RT simultaneous)
    clock.schedule_at(t_fatal_blow + 0.00, lambda: env.inject_mouse_button("right", down=True))
    clock.schedule_at(t_fatal_blow + 0.01, lambda: env.inject_mouse_button("left", down=True))
    clock.schedule_at(t_fatal_blow + 0.12, lambda: env.inject_mouse_button("right", down=False))
    clock.schedule_at(t_fatal_blow + 0.12, lambda: env.inject_mouse_button("left", down=False))

    # 8. Up-Block (RT + DPad Up)
    clock.schedule_at(t_up_block + 0.00, lambda: env.inject_mouse_button("left", down=True))
    clock.schedule_at(t_up_block + 0.01, lambda: env.inject_key(VK_1, down=True))
    clock.schedule_at(t_up_block + 0.12, lambda: env.inject_key(VK_1, down=False))
    clock.schedule_at(t_up_block + 0.12, lambda: env.inject_mouse_button("left", down=False))

    # 9. Throw (Q + X2) & Kameo (G + X1)
    clock.schedule_at(t_throw_kameo + 0.00, lambda: env.tap_key(VK_Q, hold_sec=0.045))
    clock.schedule_at(t_throw_kameo + 0.18, lambda: env.tap_key(VK_G, hold_sec=0.045))

    # 10. Mouse Wheel 2 notches up -> Y, Y
    clock.schedule_at(t_wheel_y, lambda: env.inject_mouse_wheel(240))

    # 10b. Rapid RT double-tap (Left Click x2)
    clock.schedule_at(t_rt_double + 0.00, lambda: env.inject_mouse_button("left", down=True))
    clock.schedule_at(t_rt_double + 0.032, lambda: env.inject_mouse_button("left", down=False))
    clock.schedule_at(t_rt_double + 0.064, lambda: env.inject_mouse_button("left", down=True))
    clock.schedule_at(t_rt_double + 0.096, lambda: env.inject_mouse_button("left", down=False))

    # 10c. Physical finger-roll overlap on D-Pad (Left held 40ms, Right pressed at 24ms)
    clock.schedule_at(t_roll_socd + 0.00, lambda: env.inject_key(VK_LEFT, down=True))
    clock.schedule_at(t_roll_socd + 0.024, lambda: env.inject_key(VK_RIGHT, down=True))
    clock.schedule_at(t_roll_socd + 0.048, lambda: env.inject_key(VK_LEFT, down=False))
    clock.schedule_at(t_roll_socd + 0.096, lambda: env.inject_key(VK_RIGHT, down=False))

    # 10d. F7 wake while active -> must emit L3 + A long enough for 30 Hz Chrome
    clock.schedule_at(t_f7_active, lambda: env.tap_key(input_hooks.VK_F7, hold_sec=0.04))

    # 10e. Mouse spike 1 tick before F10 stick swap -> swapped stick must start neutral, then F10 back
    clock.schedule_at(t_f10_swap - 0.012, lambda: env.inject_raw_mouse(300, 0))
    clock.schedule_at(t_f10_swap, lambda: env.tap_key(input_hooks.VK_F10, hold_sec=0.03))
    clock.schedule_at(t_f10_swap + 0.35, lambda: env.tap_key(input_hooks.VK_F10, hold_sec=0.03))

    # 11. Chrome F11 Fullscreen container HWND change (must preserve capture)
    clock.schedule_at(t_f11_full, lambda: env.tap_key(input_hooks.VK_F11, hold_sec=0.03))
    clock.schedule_at(
        t_f11_full + 0.04,
        lambda: env.set_foreground(
            hwnd=0x9001,
            pid=2001,
            exe_name="chrome.exe",
            title="Play Mortal Kombat 1 | Xbox Cloud Gaming",
        ),
    )

    # 12. ~ Momentary Clutch while holding Block (RT) -> must release RT & unclip cursor
    clock.schedule_at(t_clutch - 0.10, lambda: env.inject_mouse_button("left", down=True))
    clock.schedule_at(t_clutch, lambda: env.inject_key(input_hooks.VK_OEM_3, down=True))
    clock.schedule_at(t_clutch + 0.25, lambda: env.inject_key(input_hooks.VK_OEM_3, down=False))
    clock.schedule_at(t_clutch + 0.26, lambda: env.inject_mouse_button("left", down=False))

    # 13. F6 OSK typing "mk\r"
    clock.schedule_at(t_osk, lambda: env.tap_key(input_hooks.VK_F6, hold_sec=0.04))
    clock.schedule_at(t_osk + 0.10, lambda: env.tap_key(VK_M, hold_sec=0.02))
    clock.schedule_at(t_osk + 0.14, lambda: env.tap_key(VK_K, hold_sec=0.02))
    clock.schedule_at(t_osk + 0.18, lambda: env.tap_key(input_hooks.VK_RETURN, hold_sec=0.02))

    # 14. Hold RT + D then Alt+Tab -> must immediately drop capture and clear all controls
    clock.schedule_at(t_alt_tab - 0.20, lambda: env.inject_mouse_button("left", down=True))
    clock.schedule_at(t_alt_tab - 0.20, lambda: env.inject_key(VK_D, down=True))
    clock.schedule_at(t_alt_tab, lambda: env.inject_key(input_hooks.VK_TAB, down=True, alt=True))
    clock.schedule_at(t_alt_tab + 0.03, lambda: env.inject_key(input_hooks.VK_TAB, down=False, alt=True))
    clock.schedule_at(t_alt_tab + 0.05, lambda: env.inject_mouse_button("left", down=False))
    clock.schedule_at(t_alt_tab + 0.05, lambda: env.inject_key(VK_D, down=False))
    clock.schedule_at(t_end, lambda: clock.request_stop("mk1 sim end"))

    with env.patch_runtime(gamepad_factory=pool.create, report_hz=report_hz, max_ticks=200_000):
        try:
            rc = main_mod.run_mapper(["--profile", "Shooter", "--report-hz", str(report_hz)])
        except SimulationStop:
            rc = 0

    wall_dt = time.perf_counter() - wall_t0
    if rc != 0:
        violations.append(MK1InvariantViolation(name, "CRITICAL", "Non-zero mapper exit", f"rc={rc}"))

    frames = pool.all_frames()
    consumer = WebRTCGamepadConsumer(frames)

    # Check Python-side WebRTC invariants at 60 Hz & 30 Hz
    x_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_X)
    y_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_Y)
    r3_btn = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB)
    d_up = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP)
    d_down = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN)
    d_left = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT)
    d_right = int(vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT)

    windows = {
        "wake": (t_f7_wake, t_f7_wake + 0.5),
        "eula": (t_eula, t_eula + 0.7),
        "komboXY": (t_kombo_xy, t_kombo_xy + 0.7),
        "r3Triple": (t_r3_triple, t_r3_triple + 0.7),
        "dashFwd": (t_dash_fwd, t_dash_fwd + 0.5),
        "dashBack": (t_dash_back, t_dash_back + 0.5),
        "specialBF": (t_special_bf, t_special_bf + 0.5),
        "specialDU": (t_special_du, t_special_du + 0.5),
        "fatalBlow": (t_fatal_blow, t_fatal_blow + 0.3),
        "upBlock": (t_up_block, t_up_block + 0.3),
        "throwKameo": (t_throw_kameo, t_throw_kameo + 0.5),
        "wheelY": (t_wheel_y, t_wheel_y + 0.6),
        "rtDouble": (t_rt_double, t_rt_double + 0.5),
        "rollSocd": (t_roll_socd, t_roll_socd + 0.4),
        "f7Active": (t_f7_active, t_f7_active + 0.4),
        "idleEnd": (t_alt_tab + 0.2, t_end - 0.05),
    }

    # Check rapid combo strings at 60 Hz (native Chrome) and 30 Hz (throttled WebRTC)
    for hz in (60.0, 30.0):
        x_pulses = consumer.sampled_pulses(hz, x_btn, *windows["komboXY"])
        y_pulses = consumer.sampled_pulses(hz, y_btn, *windows["komboXY"])
        if len(x_pulses) != 2 or len(y_pulses) != 1:
            violations.append(
                MK1InvariantViolation(
                    name,
                    "HIGH",
                    f"MK1 X,X,Y kombo dropped/merged at {hz:.0f} Hz",
                    f"Expected 2 X + 1 Y pulses, got X={len(x_pulses)} Y={len(y_pulses)}",
                    t_kombo_xy,
                )
            )

        r3_pulses = consumer.sampled_pulses(hz, r3_btn, *windows["r3Triple"])
        if len(r3_pulses) != 3:
            violations.append(
                MK1InvariantViolation(
                    name,
                    "HIGH",
                    f"MK1 R3 (F) 3-hit combo dropped/merged at {hz:.0f} Hz",
                    f"Expected 3 R3 pulses, got {len(r3_pulses)}",
                    t_r3_triple,
                )
            )

        fwd_pulses = consumer.sampled_pulses(hz, d_right, *windows["dashFwd"])
        back_pulses = consumer.sampled_pulses(hz, d_left, *windows["dashBack"])
        if len(fwd_pulses) != 2:
            violations.append(
                MK1InvariantViolation(
                    name,
                    "HIGH",
                    f"MK1 Forward Dash (->, ->) merged at {hz:.0f} Hz",
                    f"Expected 2 DPAD_RIGHT pulses, got {len(fwd_pulses)}",
                    t_dash_fwd,
                )
            )
        if len(back_pulses) != 2:
            violations.append(
                MK1InvariantViolation(
                    name,
                    "HIGH",
                    f"MK1 Backdash (<-, <-) merged at {hz:.0f} Hz",
                    f"Expected 2 DPAD_LEFT pulses, got {len(back_pulses)}",
                    t_dash_back,
                )
            )

    # Check SOCD overlap on Back-Forward & Down-Up specials
    bf_frames = consumer.window_frames(*windows["specialBF"])
    if any((f.buttons & d_left) and (f.buttons & d_right) for f in bf_frames):
        bad_t = next(f.time for f in bf_frames if (f.buttons & d_left) and (f.buttons & d_right))
        violations.append(
            MK1InvariantViolation(
                name,
                "HIGH",
                "SOCD violation: DPAD_LEFT and DPAD_RIGHT simultaneously active",
                "During Back-Forward (<-, -> + X) special, artificial hold kept LEFT pressed into RIGHT",
                bad_t,
            )
        )

    du_frames = consumer.window_frames(*windows["specialDU"])
    if any((f.buttons & d_down) and (f.buttons & d_up) for f in du_frames):
        bad_t = next(f.time for f in du_frames if (f.buttons & d_down) and (f.buttons & d_up))
        violations.append(
            MK1InvariantViolation(
                name,
                "HIGH",
                "SOCD violation: DPAD_DOWN and DPAD_UP simultaneously active",
                "During Down-Up (↓, ↑) special, artificial hold kept DOWN pressed into UP",
                bad_t,
            )
        )

    # Check F10 stick swap reset stale mouse momentum (no bleed onto swapped stick)
    swap_frames = consumer.window_frames(t_f10_swap + 0.03, t_f10_swap + 0.25)
    if any(f.lx != 0 or f.ly != 0 for f in swap_frames):
        violations.append(
            MK1InvariantViolation(
                name,
                "MEDIUM",
                "F10 stick swap bled stale Right Stick momentum onto Left Stick",
                f"Non-zero lx/ly after F10 without mouse input: {[(f.lx, f.ly) for f in swap_frames[:4]]}",
                t_f10_swap,
            )
        )

    # Check F11 Fullscreen preserved capture
    deact_f11 = [
        s for s in env.overlay_history if not s.active and t_f11_full <= s.time <= t_clutch - 0.15
    ]
    if deact_f11:
        violations.append(
            MK1InvariantViolation(
                name,
                "HIGH",
                "F11 Fullscreen dropped capture in Chrome",
                f"Deactivated snapshots: {deact_f11}",
                t_f11_full,
            )
        )

    # Check ~ Clutch cleared RT immediately and unclipped cursor
    clutch_frames = consumer.window_frames(t_clutch + 0.02, t_clutch + 0.22)
    if any(f.rt != 0 for f in clutch_frames):
        violations.append(
            MK1InvariantViolation(
                name,
                "HIGH",
                "Clutch ~ did not release held Block (RT)",
                f"Found non-zero RT during clutch: {[f.rt for f in clutch_frames]}",
                t_clutch,
            )
        )

    # Check OSK typing "mk"
    osk_txt, _pos, osk_sub = consumer.decode_osk_stream(30.0, t_osk, t_alt_tab - 0.3)
    if osk_txt != "mk" or not osk_sub:
        violations.append(
            MK1InvariantViolation(
                name,
                "HIGH",
                "F6 OSK failed to type 'mk' cleanly at 30 Hz",
                f"Expected ('mk', True), got ({osk_txt!r}, {osk_sub})",
                t_osk,
            )
        )

    # Run real Headless Google Chrome browser verification
    chrome_ver: str | None = None
    chrome_res: dict[str, Any] = {}
    if use_real_chrome:
        try:
            chrome_ver, chrome_res = _run_chrome_verification(frames, windows)
            for hz_key in ("hz60", "hz30"):
                c = chrome_res.get(hz_key, {})
                if not c:
                    continue
                hz_label = c.get("sampleHz", hz_key)
                if not c.get("wakeDetected"):
                    violations.append(
                        MK1InvariantViolation(
                            name, "HIGH", f"Chrome {hz_label}Hz missed F7 wake", ""
                        )
                    )
                if not (c.get("eulaScrolled") and c.get("eulaAccepted")):
                    violations.append(
                        MK1InvariantViolation(
                            name, "HIGH", f"Chrome {hz_label}Hz missed EULA scroll/accept", str(c)
                        )
                    )
                if c.get("komboSeq") != [2, 2, 3]:
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz MK1 X,X,Y kombo mismatch",
                            f"Expected [2, 2, 3], got {c.get('komboSeq')}",
                        )
                    )
                if c.get("r3Count") != 3:
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz MK1 R3 x3 mismatch",
                            f"Expected 3, got {c.get('r3Count')}",
                        )
                    )
                if c.get("dashFwdCount") != 2 or c.get("dashBackCount") != 2:
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz MK1 D-Pad dash mismatch",
                            f"fwd={c.get('dashFwdCount')}, back={c.get('dashBackCount')}",
                        )
                    )
                if c.get("bfSocdOverlap") or c.get("duSocdOverlap"):
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz observed D-Pad SOCD overlap",
                            f"bf={c.get('bfSocdOverlap')}, du={c.get('duSocdOverlap')}",
                        )
                    )
                if not c.get("fatalBlowOk") or not c.get("upBlockOk"):
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz Fatal Blow or Up-Block failed",
                            f"fatalBlow={c.get('fatalBlowOk')}, upBlock={c.get('upBlockOk')}",
                        )
                    )
                if c.get("throwCount") != 1 or c.get("kameoCount") != 1:
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz Throw/Kameo missed",
                            f"throw={c.get('throwCount')}, kameo={c.get('kameoCount')}",
                        )
                    )
                if c.get("wheelYCount") != 2:
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "MEDIUM",
                            f"Chrome {hz_label}Hz Wheel Y pulses mismatch",
                            f"Expected 2, got {c.get('wheelYCount')}",
                        )
                    )
                if c.get("rtDoubleCount") != 2:
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz RT double-tap merged/dropped",
                            f"Expected 2 RT pulses, got {c.get('rtDoubleCount')}",
                        )
                    )
                if not c.get("f7ActiveOk"):
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz missed active F7 L3+A wake pulse",
                            "F7 while active dropped A button before WebRTC sampled it",
                        )
                    )
                if c.get("rollSocdOverlap"):
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "HIGH",
                            f"Chrome {hz_label}Hz observed finger-roll D-Pad SOCD overlap",
                            "Physical DPad Left+Right overlap emitted simultaneously",
                        )
                    )
                if not c.get("idleClean"):
                    violations.append(
                        MK1InvariantViolation(
                            name,
                            "CRITICAL",
                            f"Chrome {hz_label}Hz saw stuck state after Alt+Tab",
                            "",
                        )
                    )
            if chrome_res.get("popup_clicks") != 1:
                violations.append(
                    MK1InvariantViolation(
                        name,
                        "MEDIUM",
                        "Chrome popup button click failed in DOM",
                        f"popup_clicks={chrome_res.get('popup_clicks')}",
                    )
                )
        except Exception as exc:
            violations.append(
                MK1InvariantViolation(
                    name,
                    "HIGH",
                    "Headless Chrome verification failed",
                    f"{type(exc).__name__}: {exc}",
                )
            )

    notes.append(
        f"frames={len(frames)}, chrome={chrome_ver}, osk={osk_txt!r}, wall={wall_dt:.2f}s"
    )
    return MK1SimulationReport(
        name=name,
        report_hz=report_hz,
        virtual_duration_sec=clock.monotonic() - t0,
        wall_duration_sec=wall_dt,
        committed_frames=len(frames),
        chrome_browser_version=chrome_ver,
        chrome_results=chrome_res,
        violations=violations,
        notes=notes,
    )


def main() -> int:
    all_ok = True
    for hz in (125, 250):
        rep = run_mk1_chrome_simulation(report_hz=hz, use_real_chrome=True)
        tag = "PASS" if rep.passed else "FAIL"
        print(
            f"[{tag}] {rep.name} | frames={rep.committed_frames} | "
            f"chrome={rep.chrome_browser_version} | wall={rep.wall_duration_sec:.2f}s"
        )
        for n in rep.notes:
            print(f"       note: {n}")
        for v in rep.violations:
            t_str = f" (t={v.virtual_time:.3f}s)" if v.virtual_time is not None else ""
            print(f"       [{v.severity}] {v.title}{t_str}: {v.detail}")
        if not rep.passed:
            all_ok = False
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
