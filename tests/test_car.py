"""CC1 protocol fixtures independent of the optional STM32 project."""
from binascii import crc_hqx
from types import SimpleNamespace
import time

import bleak
import pytest
import serial

from looptrial import api, car, engine, live
from looptrial.hardware import HardwareError


URI = "car://COM777"
BLE = "car://ble/BD-BT26?write=ffe2"
DEFAULT = [65,9,3,50,7,9,70,45,45,250,0,0,118,62,0,0,0,1,1,1,1,100,10,26,0]
DATA = [2,0,1,-3,-27,632,668,6,7,100,103,90,-32768,10,3]


def crc(data):
    return crc_hqx(data, 65535)


class Fixture:
    def __init__(self):
        self.cfg = car.CONFIG.pack(*DEFAULT)
        self.saved = self.cfg
        self.clock = 8000
        self.data = list(DATA)
        self.data[0] = 0
        self.enabled = True
        self.fault = ""
        self.sent = []
        self.connections = 0
        self.pending = bytearray()
        self.buffer = bytearray()
        self.closed = False
        self.rows = [car.SAMPLE.pack(20*i,*DATA) for i in range(8)]
        self.rows += [car.SAMPLE.pack(153,5,3,0,0,0,0,0,0,0,0,0,0,-32768,15,3)]
        self.pixels = bytes((x % 256 for x in range(160*30)))

    def answer(self, command, *args):
        fault = self.fault
        if command == "H":
            swapped = (fault == "swap" and self.sent.count("H") >= 2) or (fault == "after_write" and "W" in self.sent)
            ident = "FFFF0000" if swapped else "ABCD1234"
            return "OK CC1 F407VE 1 " + ("1234" if fault == "device" else "5640") + " " + ident
        if command == "R":
            return f"OK {crc(self.cfg)} {self.cfg.hex()}"
        if command == "D":
            near = 161 if fault == "bad_diag" else 118
            return "OK " + car.DIAG.pack(-2300,2400,127,4,50,320,114,150,near,62).hex()
        if command == "T":
            self.clock += 0 if fault == "reboot" else 20
            return f"OK {self.clock} {crc(self.cfg)} {int(self.enabled)} {car.LIVE.pack(*self.data).hex()}"
        if command == "W":
            digest, *params = map(int,args)
            assert self.enabled and len(params) == 9 and digest == crc(self.cfg)
            if fault == "changed":
                self.cfg = car.CONFIG.pack(95,*DEFAULT[1:])
                return "ERR CHANGED"
            self.cfg = car.CONFIG.pack(*params,*car.CONFIG.unpack(self.cfg)[9:])
            return f"OK {crc(self.cfg)}"
        if command == "S":
            if fault == "empty":
                return "ERR EMPTY"
            record = 42 if fault != "stale" or self.sent.count("S") < 2 else 43
            return f"OK {record} {len(self.rows)} {crc(b''.join(self.rows))} {self.saved.hex()}"
        if command == "F":
            token, offset = map(int,args)
            assert token == 42
            if fault == "unplug" and offset:
                raise OSError("unplug")
            out = self.rows[offset:offset+6]
            if fault == "mix" and offset:
                out[0] = car.SAMPLE.pack(120, *DATA[:-2], 35, 3)
            return f"OK {offset} {len(out)} {b''.join(out).hex()}"
        if command == "I":
            dots = ("FFFEEF" if fault == "bad_marker" else "FF8050") * 25
            return f"OK 9 160 30 80 1 0 1 -3 128 {self.saved.hex()} {dots}"
        if command == "P":
            assert args[0] == "9"
            offset = int(args[1])
            data = self.pixels[offset:offset+192]
            return f"OK {offset} {len(data)} {data.hex()}"
        raise AssertionError(command)

    def write(self, data):
        self.pending.extend(data)
        if self.pending.endswith(b"\n"):
            body, check = self.pending[:-1].split(b"*")
            self.pending.clear()
            assert check == f"{crc(body):04X}".encode()
            prefix, op, *args = body.decode().split()
            self.sent.append(op)
            result = self.answer(op,*args)
            text = f"{prefix} {result.upper()}".encode()
            bad = self.fault == "crc" or (self.fault == "ack" and op == "W")
            if self.fault == "oversize":
                text = text + b"X"*500
            self.buffer.extend(b"@0 OK old\n" + text + f"*{crc(text)^bad:04X}\n".encode())
        return len(data)

    def read_until(self, sep, size):
        i = self.buffer.find(sep)
        n = min(13,size,i+1 if i >= 0 else len(self.buffer))
        out = self.buffer[:n]
        del self.buffer[:n]
        return out

    def close(self):
        self.closed = True


@pytest.fixture
def dev(tmp_path,monkeypatch):
    peer = Fixture()
    monkeypatch.setenv("LOOPTRIAL_HOME",str(tmp_path))
    def connect(port,baud,**kwargs):
        assert port == "COM777" and baud in (9600,115200)
        peer.closed = False
        peer.connections += 1
        return peer
    monkeypatch.setattr(serial,"Serial",connect)
    return peer


def test_temporary_verified_and_private(dev):
    info = engine.describe(URI)
    assert info["writable"] and info["status"]["imu"] == 0
    assert info["sensor"] == "OV5640" and info["panel"]["near"] == 118
    assert info["diagnostics"] == dict(left_counts=-2300, right_counts=2400, frames=127,
                                       camera_errors=4, fps=50, vision_us=320, threshold=114,
                                       contrast=150, span_near=118, span_far=62)
    result = engine.apply_parameters(URI,{"speed":90.0,"wheel_i":0})
    assert dev.sent.count("W") == 1 and dev.closed
    assert result["verified"] == result["before"] | {"speed":90,"wheel_i":0}
    assert "COM777" not in str(result) and "ABCD1234" not in str(result)
    assert engine.writes(URI)[0]["verified"] == result["verified"]
    for invalid in [{"pwm_cap":500},{"speed":601},{"steer_p":3.4},{"feed":True}]:
        with pytest.raises(ValueError):
            engine.apply_parameters(URI,invalid)
    assert dev.sent.count("W") == 1


@pytest.mark.parametrize("method",["radio","drive","panel"])
def test_never_write_when_locked(dev,method):
    uri = URI
    if method == "radio":
        uri += "?baud=9600"
    elif method == "drive":
        dev.data[0] = 2
    else:
        dev.enabled = False
    with pytest.raises(engine.Problem) as caught:
        engine.apply_parameters(uri,{"speed":80})
    assert caught.value.code == "cc1_locked" and "W" not in dev.sent
    assert caught.value.details["receipt"]["state"] == "unchanged"


@pytest.mark.parametrize("fault,value",[("ack",85),("changed",95)])
def test_no_blind_rollback_or_repeat(dev,fault,value):
    dev.fault = fault
    with pytest.raises(engine.Problem) as caught:
        engine.apply_parameters(URI,{"speed":85})
    receipt = caught.value.details["receipt"]
    assert dev.sent.count("W") == 1 and receipt["state"] == "observed_after_error"
    assert receipt["last_readback"]["speed"] == value


def test_identity_guard(dev):
    dev.fault = "swap"
    with pytest.raises(engine.Problem) as caught:
        engine.apply_parameters(URI,{"speed":85})
    assert caught.value.code=="wrong_device" and "W" not in dev.sent
    assert caught.value.details["receipt"]["state"]=="unknown"


@pytest.mark.parametrize("fault",["crc","oversize","device"])
def test_handshake_fail_closed(dev,fault):
    dev.fault = fault
    with pytest.raises(HardwareError):
        engine.describe(URI)
    assert dev.sent == ["H"] and dev.closed


def test_identity_guard_after_write(dev):
    dev.fault = "after_write"
    with pytest.raises(engine.Problem) as caught:
        engine.apply_parameters(URI, {"speed": 85})
    assert caught.value.code == "wrong_device" and dev.sent.count("W") == 1
    assert caught.value.details["receipt"]["state"] == "unknown"


def test_image_identity_and_bad_diagnostics(dev):
    dev.fault = "bad_diag"
    with pytest.raises(HardwareError):
        engine.describe(URI)
    dev.fault = "bad_marker"
    with pytest.raises(HardwareError, match="marker"):
        engine.car_image(URI)
    assert "P" not in dev.sent
    dev.sent.clear()
    dev.fault = "swap"
    with pytest.raises(HardwareError, match="Device changed"):
        with car.session(URI):
            car.current(URI).image()
    assert dev.closed and "W" not in dev.sent


def test_recorded_parameters_and_offline_reevaluation(dev,monkeypatch):
    engine.apply_parameters(URI,{"speed":100})
    result = engine.run_experiment(URI,"last_run",goals={"error_p95":{"le":4}},
                                   constraints={"fault":{"le":0}})
    assert result["status"]=="completed" and result["passed"] is False
    assert result["metrics"]["stop_code"]==3 and result["metrics"]["drive_samples"]==8
    assert result["parameters"]["speed"]==65 and result["device_state"]["values"]["speed"]==100
    start=next(e for e in engine.timeline(URI) if e["kind"]=="run_started")
    assert start["details"]["values"]["speed"]==65
    assert result["setup"]["sensor"]=="OV5640" and "last_parameter_write" not in result
    second = engine.run_experiment(URI,"last_run")
    dev.saved = car.CONFIG.pack(*DEFAULT[:11], 1, *DEFAULT[12:])
    third = engine.run_experiment(URI,"last_run")
    monkeypatch.setattr(serial,"Serial",lambda *args,**kw:pytest.fail("offline review opened a port"))
    assert engine.review(result["id"])["recomputed"]
    with pytest.raises(engine.Problem) as caught:
        engine.compare(result["id"],second["id"])
    assert "duplicate on-board recording" in caught.value.details["differences"]
    with pytest.raises(engine.Problem) as caught:
        engine.compare(result["id"],third["id"])
    assert "setup" in caught.value.details["differences"]


@pytest.mark.parametrize("fault,kept",[("unplug",6),("mix",9),("empty",0),("stale",9),("gap",6)])
def test_damaged_log_not_accepted(dev,fault,kept):
    dev.fault = fault
    if fault=="gap":
        dev.rows[6]=car.SAMPLE.pack(123,*DATA)
    result = engine.run_experiment(URI,"last_run")
    assert result["status"]=="failed" and result["samples"]==kept, result
    assert not engine.review(result["id"])["recomputed"] and "W" not in dev.sent


def test_capture_missing_event_and_restarted_clock(dev):
    result = engine.run_experiment(URI,"capture",{"samples":3.0,"period_ms":30},
                                   goals={"error_p95":{"le":100}})
    assert result["status"]=="completed" and not result["passed"]
    assert "no qualifying samples" in result["checks"]["goals"][0]["reason"]
    assert engine.review(result["id"])["recomputed"]
    dev.fault="reboot"
    result = engine.run_experiment(URI,"capture",{"samples":3,"period_ms":30})
    assert result["status"]=="failed" and result["error"]["code"]=="sample_gap"


def test_cancel_stops_download_only(dev):
    with car.session(URI):
        board = car.current(URI)
        board.prepare("last_run")
        with pytest.raises(HardwareError) as caught:
            board.acquire(URI,"last_run",{},None,lambda: True)
        assert caught.value.code=="cancelled"
    assert dev.sent == ["H","S"] and dev.closed


def test_shared_session_telemetry(dev,monkeypatch):
    workbench=live.LiveSession()
    monkeypatch.setattr(engine,"runtime",workbench)
    try:
        api.call("connect",{"uri":URI})
        dev.cfg = car.CONFIG.pack(85,*DEFAULT[1:])
        dev.enabled=False
        deadline = time.monotonic()+2
        while time.monotonic() < deadline and workbench.snapshot()["values"]["speed"] != 85:
            time.sleep(.02)
        snap = workbench.snapshot()
        assert snap["connected"] and snap["values"]["speed"]==85 and not snap["info"]["writable"]
        assert bytes.fromhex(api.call("car_image",{"uri":URI,"stopped":True})["intensity_hex"])==dev.pixels
        # One port open. A second H checks identity after the last image block.
        assert dev.connections == 1 and dev.sent.count("H") == 2
    finally:
        workbench.close()


def test_ble_fragments_and_read_only(dev, monkeypatch):
    async def scan(**kw):
        return {"x":(SimpleNamespace(name="BD-BT26",address="00"),SimpleNamespace(local_name="BD-BT26"))}

    class Bridge:
        def __init__(self,*args,**kw):
            self.services=self
            self.is_connected=True
        async def __aenter__(self): return self
        async def __aexit__(self,*args): self.is_connected=False
        def get_service(self,uuid): return self
        def get_characteristic(self,uuid):
            return SimpleNamespace(properties=["write"] if "ffe2" in uuid else ["notify"])
        async def start_notify(self,characteristic,handler): self.handler=handler
        async def write_gatt_char(self,char,data,response):
            assert response and len(data)<=20
            dev.write(data)
            while dev.buffer:
                self.handler(None,bytes(dev.buffer[:19]))
                del dev.buffer[:19]
    monkeypatch.setattr(bleak.BleakScanner,"discover",scan)
    monkeypatch.setattr(bleak,"BleakClient",Bridge)
    info=engine.describe(BLE)
    assert not info["writable"] and info["instance"]==engine.describe(URI)["instance"]
    assert engine.run_experiment(BLE,"last_run")["status"]=="completed"
    with pytest.raises(engine.Problem):
        engine.apply_parameters(BLE,{"speed":60})
    assert "W" not in dev.sent
