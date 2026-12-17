"""CC1 line-following car. All motion and flash writes require local controls."""
from __future__ import annotations

from binascii import crc_hqx
from contextlib import contextmanager
from contextvars import ContextVar
import asyncio
import math
import re
import secrets
from struct import Struct
import threading
import time

import serial

from . import car_radio as radio
from .hardware import HardwareError, TransportRunner, _integer, _transport, _validate

PARAMS = {
    "speed": _integer(20, 600, 65, "0.1 count/10ms"),
    "steer_p": _integer(1, 30, 9, "permille/px"),
    "steer_d": _integer(0, 30, 3, "permille/(px/20ms)"),
    "slow": _integer(0, 75, 50, "%"),
    "wheel_p": _integer(1, 80, 7, "permille/(count/10ms)"),
    "wheel_i": _integer(0, 100, 9, "0.1 permille/count"),
    "feed": _integer(0, 800, 70, "0.1 permille/(count/10ms)"),
    "bias_l": _integer(0, 250, 45, "permille"), "bias_r": _integer(0, 250, 45, "permille"),
}
PANEL = {
    "pwm_cap": (100, 850), "course": (0, 2), "offset": (-25, 25), "near": (40, 220),
    "far": (16, 140), "mirror": (0, 1), "flip": (0, 1), "swap": (0, 1), "motor1": (-1, 1),
    "motor2": (-1, 1), "encoder1": (-1, 1), "encoder2": (-1, 1), "test_pwm": (50, 200),
    "exposure_ms_ov5640": (1, 16), "min_contrast": (10, 100), "counts_per_m": (0, 24000),
}
SIGNALS = {
    "mode": "code", "stop": "code", "road": "code", "error": "px/160", "turn": "permille",
    "target_l": "count/10ms", "target_r": "count/10ms", "actual_l": "count/10ms",
    "actual_r": "count/10ms", "pwm_l": "permille", "pwm_r": "permille", "quality": "%",
    "gyro_z": "deg/s", "age": "ms", "verified": "mask",
}
STOPS = ["idle", "key", "old_frame", "lost", "reverse", "stalled", "overspeed", "long_cross",
         "timeout", "align", "test_wheels", "timer", "camera", "wheel_moving", "other_wheel",
         "ble_lost", "trial_end", "remote_stop", "need_arm", "gate_error", "edge_risk"]
MODES = ["park", "countdown", "drive", "test_left", "test_right", "fault"]
ROADS = ["lost", "good", "cross", "partial"]
METRICS = {k: {"unit": u} for k, u in {
    "duration_s": "s", "max_gap_ms": "ms", "drive_samples": "samples", "guidance_samples": "samples",
    "cross_samples": "samples", "partial_samples": "samples", "pwm_peak": "permille",
    "frame_age_peak_ms": "ms", "stop_code": "code", "fault": "flag",
}.items()}
METRICS["error_p95"] = {"unit": "px/160", "requires_event": "guidance_samples"}
for side in ("l", "r"):
    METRICS["mae_" + side] = {"unit": "count/10ms", "requires_event": "drive_samples"}
SPEC = {
    "id": "carcheck", "version": "CC1/1", "source": "camera-differential-drive",
    "description": "Local keys control motion and persistence. USB tuning uses LINK. Paired BT1 tuning requires verified wheels and scale. "
                   "Timing measures the observed interval, never an official lap.",
    "signals": {"t": {"unit": "s"}, "imu": {"unit": "flag"}, **{k: {"unit": u} for k, u in SIGNALS.items()}},
    "parameters": PARAMS, "telemetry": True,
    "codes": {"mode": MODES, "road": ROADS, "stop": STOPS},
    "actions": {
        "capture": {"description": "Observe current state. No motion command.",
                    "conditions": {"samples": _integer(2, 600, 30, "sample"),
                                   "period_ms": _integer(30, 1000, 100, "ms")},
                    "metrics": METRICS},
        "last_run": {"description": "Download the last recorded segment with its original settings. "
                                   "Repeat downloads do not count as new runs.",
                     "conditions": {}, "metrics": METRICS},
    },
}
CONFIG = Struct("<25h")
SAMPLE = Struct("<H15h")
LIVE = Struct("<15h")
DIAG = Struct("<iiIIIIBBBB")
COUNTERS = ("left_counts", "right_counts", "frames", "camera_errors", "fps", "vision_us",
            "threshold", "contrast", "span_near", "span_far")
_active = ContextVar("cc1_session", default=None)


def crc(data):
    return crc_hqx(data, 0xffff)


def _require(ok, message="Malformed CC1 response."):
    if not ok:
        raise HardwareError("bad_frame", message)


def _uint(value, limit=0xffffffff):
    _require(re.fullmatch(r"[0-9]{1,10}", value) and int(value) <= limit)
    return int(value)


def _binary(value, size):
    _require(len(value) == size * 2 and re.fullmatch("[0-9A-F]+", value))
    return bytes.fromhex(value)


def _decode(data):
    values = CONFIG.unpack(data)
    params = _validate(dict(zip(PARAMS, values)), PARAMS)
    panel = dict(zip(PANEL, values[len(PARAMS):]))
    _require(all(lo <= panel[k] <= hi for k, (lo, hi) in PANEL.items()))
    _require(panel["near"] >= panel["far"] and all(values[17:21]))
    _require(not panel["counts_per_m"] or panel["counts_per_m"] >= 800)
    return params, panel


def _row(tick, values):
    d = dict(zip(SIGNALS, values, strict=True))
    _require(0 <= d["mode"] < len(MODES) and 0 <= d["stop"] < len(STOPS) and 0 <= d["road"] < len(ROADS))
    _require(0 <= d["verified"] <= 3 and 0 <= d["age"] <= 30000 and 0 <= d["quality"] <= 100)
    _require(abs(d["turn"]) <= 780 and all(0 <= d["pwm_" + side] <= 850 for side in "lr"))
    d["imu"] = int(d["gyro_z"] != -32768)
    if not d["imu"]:
        d["gyro_z"] = 0
    d["target_l"] /= 100
    d["target_r"] /= 100
    return {"t": tick / 200, **d}


def metrics(uri, action, conditions, rows):
    moving = [r for r in rows if r["mode"] == 2]
    errors = sorted(abs(r["error"]) for r in moving if r["road"] in (1, 3))
    result = dict(duration_s=round(rows[-1]["t"] - rows[0]["t"], 6),
                  max_gap_ms=round(max(b["t"] - a["t"] for a, b in zip(rows, rows[1:])) * 1000, 6),
                  drive_samples=len(moving), guidance_samples=len(errors),
                  cross_samples=sum(r["road"] == 2 for r in moving),
                  partial_samples=sum(r["road"] == 3 for r in moving),
                  pwm_peak=max(max(r["pwm_l"], r["pwm_r"]) for r in rows),
                  frame_age_peak_ms=max(r["age"] for r in rows),
                  stop_code=rows[-1]["stop"], fault=int(any(r["mode"] == 5 for r in rows)),
                  error_p95=errors[math.ceil(.95 * len(errors)) - 1] if errors else 0)
    for side in "lr":
        result["mae_" + side] = sum(abs(r["target_" + side] - r["actual_" + side])
                                    for r in moving) / max(1, len(moving))
    return result


class _BlePipe(TransportRunner):
    """CC1 with optional BT1 over the same FFE0/FFE1 UART bridge as the LT1 demo."""

    async def _connect(self):
        self._write, self._read = await self._stack.enter_async_context(_transport(self.uri))
        self._buffer = bytearray()

    async def _bounded_write(self, frame):
        async with asyncio.timeout(1.2):
            await self._write(frame)

    def write(self, frame):
        self._submit(self._bounded_write(frame))
        return len(frame)

    def read_until(self, end, size):
        if not self._buffer:
            self._buffer.extend(self._submit(self._read()))
        pos = self._buffer.find(end)
        n = min(size, pos + 1 if pos >= 0 else len(self._buffer))
        result = bytes(self._buffer[:n])
        del self._buffer[:n]
        return result


def _endpoint(uri):
    if uri.startswith("car://ble/"):
        return "ble://" + uri.removeprefix("car://ble/"), 9600
    match = re.fullmatch(r"car://(COM[1-9][0-9]*|/dev/[\w.-]+(?:/[\w.-]+)*)(?:\?baud=(9600|115200))?", uri)
    if not match or ".." in match[1].split("/"):
        raise ValueError("Use car://COM7 or car:///dev/ttyUSB0; append ?baud=9600 for the radio.")
    return match[1], int(match[2] or 115200)


def _abort(cancelled, rows):
    if cancelled():
        raise HardwareError("cancelled", "Stopped reading. Use an on-car key to stop the vehicle.", rows=rows)


class LiveBoard:
    metrics = staticmethod(metrics)
    # A second write could undo a concurrent change made from the panel.
    read_only_recovery = True

    def __init__(self, uri):
        from .engine import instance_alias
        self.uri = uri
        port, self.baud = _endpoint(uri)
        self._lock = threading.RLock()
        self._seq = secrets.randbits(30)
        self._cfg = self._saved = self._last = None
        self._index = 0
        self._next_diagnostics = 0.0
        self._auth = self.boot_id = None
        self._key = radio.local_key() if self.baud == 9600 else None
        self._last_signed = self._defer_poll = 0.0
        self._beat_sample = None
        self.readback_changed = False
        self.observed_parameters = None
        self.status = {}
        self.uart = (_BlePipe(port) if port.startswith("ble://")
                     else serial.Serial(port, self.baud, timeout=.12, write_timeout=.6))
        try:
            hello = self.rpc("H")
            if (len(hello) != 5 or hello[:3] != ["CC1", "F407VE", "1"] or hello[3] not in ("5640", "7670")
                    or not re.fullmatch("[0-9A-F]{8}", hello[4])):
                raise HardwareError("wrong_device", "Expected CarCheck with CC1 firmware v1.")
            self.sensor = "OV" + hello[3]
            self.alias = instance_alias("CC1/" + hello[4])
            self._hello = hello
            if self._key:
                self._establish()
        except BaseException:
            self.uart.close()
            raise

    def close(self):
        with self._lock:
            self.uart.close()

    def _establish(self):
        nonce = radio.challenge()
        self.rpc("K " + nonce, nonce=nonce)

    def rpc(self, cmd, *, nonce=None):
        with self._lock:
            if self._auth and nonce is None and time.monotonic() - self._last_signed >= 6:
                self._establish()
            self._seq = (self._seq + 1) & 0xffffffff
            prefix = f"@{self._seq} ".encode()
            body = prefix + cmd.encode("ascii")
            frame = body + f"*{crc(body):04X}".encode()
            signed = self._auth if nonce is None else None
            if signed:
                frame += b"!" + radio.mac(signed,b">",frame)
            # A previous BLE disconnect may have left a partial line in the UART.
            if self._key and cmd == "H" and not signed:
                frame = b"\n" + frame
            frame += b"\n"
            if self.uart.write(frame) != len(frame):
                raise HardwareError("io_error", "Incomplete serial request.", state_unknown=True)
            deadline = time.monotonic() + 1.6
            buf = bytearray()
            while time.monotonic() < deadline:
                buf.extend(self.uart.read_until(b"\n", size=464-len(buf)))
                _require(len(buf) < 464, "Oversized serial response.")
                if not buf.endswith(b"\n"):
                    continue
                line = bytes(buf[:-1])
                buf.clear()
                if not line.startswith(prefix):
                    continue
                wire, mark, tag = line.partition(b"!")
                if signed:
                    radio.verify(signed, b"<", wire, tag)
                    self._last_signed = time.monotonic()
                elif nonce is None:
                    _require(not mark)
                raw, sep, check = wire.partition(b"*")
                _require(sep and check == f"{crc(raw):04X}".encode(), "CC1 CRC mismatch.")
                _require(all(32 <= c <= 126 for c in raw))
                parts = raw[len(prefix):].decode("ascii").split(" ")
                _require(len(parts) >= 2 and all(parts))
                if parts[0] == "ERR":
                    code = parts[1]
                    hint = {"LOCKED": "Use USB on LINK or the matching BT1 kit with verified wheels and scale.",
                            "RNG": "Radio control disabled. Check STM32 clock and RNG.",
                            "VIEW": "Recheck the camera on a centred straight with both edges visible.",
                            "UNSAFE": "Trial prerequisites, session or step limits not met.",
                            "EXPIRED": "Supervision expired. Stop locally and start a fresh trial.",
                            "EMPTY": "No complete capture in RAM.",
                            "STALE": "The buffer changed. Read it again.",
                            "RUNNING": "Stop with a local key before downloading.",
                            "CHANGED": "Read settings again before applying.",
                            "BUSY": "Settings or the panel changed during the write."}.get(code, "CC1 request rejected.")
                    raise HardwareError("cc1_" + code.lower(), hint)
                _require(parts[0] == "OK")
                if nonce is not None:
                    self._auth, self.boot_id = radio.accept(self._key,nonce,self._hello,parts[1:],wire,tag,self.boot_id)
                    self._last_signed = time.monotonic()
                return parts[1:]
            raise HardwareError("timeout", "No matching CC1 response. Check port, baud and board state.",
                                state_unknown=True)

    def check_identity(self):
        if self.rpc("H") != self._hello:
            raise HardwareError("wrong_device", "Device changed. Reconnect the expected board.", state_unknown=True)

    def _config(self):
        with self._lock:
            result = self.rpc("R")
            _require(len(result) == 2)
            data = _binary(result[1], CONFIG.size)
            _require(_uint(result[0], 65535) == crc(data), "Invalid configuration checksum.")
            self.observed_parameters, panel = _decode(data)
            self.status = self.status | {"panel": panel}
            self._cfg = data
            self.readback_changed = False
            return data

    def _sample(self):
        with self._lock:
            result = self.rpc("T")
            _require(len(result) == 4)
            tick, digest = _uint(result[0]), _uint(result[1], 65535)
            row = _row(tick, LIVE.unpack(_binary(result[3], LIVE.size)))
            writable = bool(_uint(result[2], 1)) and (self.baud == 115200 or bool(self._auth)) and row["mode"] in (0, 5)
            self.status = self.status | {"writable": writable, "status": row}
            return row, digest, writable

    def _diagnostics(self):
        reply = self.rpc("D")
        _require(len(reply) == 1)
        diag = dict(zip(COUNTERS, DIAG.unpack(_binary(reply[0], DIAG.size)), strict=True))
        _require(diag["span_near"] <= 160 and diag["span_far"] <= 160)
        self.status = self.status | {"diagnostics": diag}
        self._next_diagnostics = time.monotonic() + (1 if self.baud == 115200 else 2)
        return diag

    def describe(self, uri):
        with self._lock:
            data = self._config()
            diag = self._diagnostics()
            row, digest, writable = self._sample()
            if digest != crc(data):
                raise HardwareError("cc1_changed", "Settings changed during describe. Read again.")
            return SPEC | {"instance": self.alias, "sensor": self.sensor, "panel": _decode(data)[1],
                           "writable": writable, "status": row, "diagnostics": diag,
                           "radio_authenticated": bool(self._auth), "radio_port": self.baud == 9600}

    def read(self, uri):
        return _decode(self._config())[0]

    def apply(self, uri, values):
        with self._lock:
            if self._cfg is None or values.keys() != PARAMS.keys():
                raise HardwareError("invalid_input", "Read settings and provide all CC1 parameters.")
            params = _validate(values, PARAMS)
            row, digest, writable = self._sample()
            if not writable or row["mode"] not in (0, 5):
                raise HardwareError("cc1_locked", "Park on USB LINK or verify both wheels and scale on paired BT1.")
            self.check_identity()
            if digest != crc(self._cfg):
                raise HardwareError("cc1_changed", "Local settings changed before the write.")
            expected = CONFIG.pack(*params.values(), *_decode(self._cfg)[1].values())
            ack = self.rpc(f"W {digest} " + " ".join(map(str, params.values())))
            _require(len(ack) == 1 and _uint(ack[0], 65535) == crc(expected), "Wrong CC1 write receipt.")
            self.check_identity()
            if self._config() != expected:
                raise HardwareError("readback_mismatch", "Full CC1 readback differs from requested state.")
            return params

    def panel(self, action="inspect", values=None, expected_crc=None):
        code, args = radio.arguments(action, values)
        if not self._auth:
            raise HardwareError("pairing_required", "Use the matching local CarCheck key and the BLE or H3 link.")
        with self._lock:
            fields = ["J", str(code)]
            if code not in (0,10,11,12):
                if expected_crc is None:
                    expected_crc = crc(self._config())
                if type(expected_crc) is not int or not 0 <= expected_crc <= 65535:
                    raise ValueError("expected_crc must be an unsigned 16-bit integer.")
                fields.append(str(expected_crc))
            elif expected_crc is not None:
                raise ValueError("This operation does not take expected_crc.")
            result = self.rpc(" ".join(fields + list(map(str,args))))
            _require(len(result) == 1)
            state = radio.parse(_binary(result[0],radio.PACK.size))
            _require(state["stop"] < len(STOPS))
            # A background telemetry poll must never keep a trial alive or
            # compete with its authenticated foreground heartbeats.
            self._defer_poll = time.monotonic()+1.4 if state["armed"] else 0.0
            self._beat_sample = None
            if state["armed"]:
                row = _row(state["tick"], [state[k] for k in
                           ("mode","stop","road","error","turn","goal_l","goal_r","actual_l","actual_r",
                            "pwm_l","pwm_r","quality","gyro_z","age_ms","verified")])
                self.status = self.status | {"writable":False, "status":row,
                                             "trial":{k:state[k] for k in ("speed","gates","laps","best")}}
                self._beat_sample = row, state["config_crc"]
            else:
                self.status.pop("trial",None)
            return state | {"instance":self.alias,"boot_id":self.boot_id,"sensor":self.sensor,
                            "mode_name":MODES[state["mode"]],"stop_name":STOPS[state["stop"]],
                            "road_name":ROADS[state["road"]]}

    def telemetry(self):
        with self._lock:
            if time.monotonic() < self._defer_poll:
                if not self._beat_sample:
                    return []
                row, digest = self._beat_sample
                self._beat_sample = None
            else:
                self.status.pop("trial",None)
                if time.monotonic() >= self._next_diagnostics:
                    self._diagnostics()
                row, digest, _ = self._sample()
            self.readback_changed = self._cfg is not None and digest != crc(self._cfg)
            if row["t"] == self._last:
                return []
            self._last = row["t"]
            self._index += 1
            return [{"seq": self._index, **row}]

    def prepare(self, action):
        """Keep a historical recording's parameters distinct from the current readback."""
        self._baseline = self._cfg
        self._saved = None
        data = self._baseline
        context = {}
        if action == "last_run":
            saved = self.rpc("S")
            _require(len(saved) == 4)
            token, count, digest = _uint(saved[0]), _uint(saved[1], 1802), _uint(saved[2], 65535)
            _require(token and count >= 2)
            data = _binary(saved[3], CONFIG.size)
            self._saved = saved
            context["recording"] = {"token": token, "samples": count, "crc16": digest}
            if self._auth:
                state = self.panel()
                _require(token == state["token"] and count == state["rows"], "Recording changed.")
                context["segment"] = state["sections"]
        params, panel = _decode(data)
        return {"parameters": params, "setup": {"sensor": self.sensor, **panel}, **context}

    def _chunk(self, command, token, offset, remaining, end=""):
        result = self.rpc(f"{command} {token} {offset}" + end)
        _require(len(result) == 3 and _uint(result[0]) == offset, "CC1 offset mismatch.")
        n = _uint(result[1], min(remaining, 6 if command == "F" else 192))
        _require(n > 0)
        return _binary(result[2], n * (SAMPLE.size if command == "F" else 1))

    def _log(self, rows, cancelled):
        token, count, digest, _ = self._saved
        count = int(count)
        checksum, prev = 0xffff, -1
        while len(rows) < count:
            _abort(cancelled, rows)
            chunk = self._chunk("F", token, len(rows), count - len(rows))
            checksum = crc_hqx(chunk, checksum)
            for tick, *values in SAMPLE.iter_unpack(chunk):
                final = len(rows) == count - 1
                _require(tick > prev and tick <= 36000 and (tick - prev <= 20 if final else tick == len(rows)*20),
                         "CC1 recording gap or restarted clock.")
                row = _row(tick, values)
                _require((row["mode"] in (0, 5) and row["stop"] != 0) if final else row["mode"] == 2,
                         "Incomplete CC1 drive.")
                rows.append(row)
                prev = tick
        self.check_identity()
        _require(checksum == int(digest) and self.rpc("S") == self._saved, "Recording changed or CRC mismatch.")

    def acquire(self, uri, action, conditions, params, cancelled=lambda: False):
        rows = []
        try:
            if action == "last_run":
                self._log(rows, cancelled)
            elif action == "capture":
                for i in range(int(conditions["samples"])):
                    _abort(cancelled, rows)
                    started = time.monotonic()
                    row, digest, _ = self._sample()
                    if digest != crc(self._baseline):
                        raise HardwareError("readback_mismatch", "CC1 settings changed during capture.")
                    if rows and row["t"] <= rows[-1]["t"]:
                        raise HardwareError("sample_gap", "Device clock did not advance.")
                    rows.append(row)
                    if i + 1 < conditions["samples"]:
                        deadline = started + conditions["period_ms"] / 1000
                        while (delay := deadline - time.monotonic()) > 0:
                            _abort(cancelled, rows)
                            time.sleep(min(delay, .05))
                self.check_identity()
                if self._config() != self._baseline:
                    raise HardwareError("readback_mismatch", "CC1 settings changed during capture.")
            else:
                raise ValueError("Unknown CC1 action")
        except HardwareError as error:
            error.rows = rows
            raise
        except (OSError, ValueError) as error:
            raise HardwareError("io_error", str(error), rows=rows, state_unknown=True) from error
        return rows

    def image(self, stopped=False):
        result = self.rpc("I 1" if stopped else "I")
        _require(len(result) == 11 and result[1] == ("160" if self.sensor == "OV5640" else "120")
                 and result[2] == "30")
        token, width, height = _uint(result[0]), int(result[1]), 30
        _require(token and re.fullmatch("-?[0-9]{1,4}", result[3]) and re.fullmatch("-?[0-9]{1,4}", result[7]))
        params, panel = _decode(_binary(result[9], CONFIG.size))
        raw_markers = _binary(result[10], 3*25)
        _require(all(x == 255 or x < width for x in raw_markers), "Invalid CC1 edge marker.")
        markers = [[-1 if x == 255 else x for x in raw_markers[i:i+3]] for i in range(0, 75, 3)]
        data = bytearray()
        while len(data) < width * height:
            data.extend(self._chunk("P", token, len(data), width * height - len(data), " 1" if stopped else ""))
        self.check_identity()
        return dict(format="CC1/1", sensor=self.sensor, instance=self.alias, stopped=stopped, token=token,
                    width=width, height=height, row_stride=4, intensity_hex=data.hex(), markers=markers,
                    tracker={"seed": int(result[3]), "trusted": _uint(result[4], 1), "crossing": _uint(result[5], 1)},
                    output={"road": _uint(result[6], 3), "error": int(result[7]), "threshold": _uint(result[8], 255)},
                    parameters=params, panel=panel)


def current(uri):
    board = _active.get()
    if board is not None and board.uri == uri:
        return board
    return None


@contextmanager
def session(uri):
    board = LiveBoard(uri)
    token = _active.set(board)
    try:
        yield
    finally:
        _active.reset(token)
        board.close()
