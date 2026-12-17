"""Paired CC1/BT1 fixtures. No radio or physical board is opened."""
from hashlib import blake2s
import json
from struct import pack
from types import SimpleNamespace

import bleak
import pytest

from looptrial import api, car, car_radio as radio, engine, live
from looptrial.hardware import HardwareError
from test_car import BLE, Fixture, crc

SECRET = bytes(range(32))


def tag(key,direction,wire):
    return blake2s(direction+wire,key=key).digest()[:16].hex().upper().encode()


class Peripheral(Fixture):
    def __init__(self):
        super().__init__()
        self.boot = "A0"*16
        self.epoch = 0
        self.link = None
        self.tamper = False
        self.plain = False
        self.max_chunk = 0
        self.armed = False
        self.bad = False
        self.ended = False

    def write(self,chunk):
        self.max_chunk = max(len(chunk),self.max_chunk)
        self.pending.extend(chunk)
        if not self.pending.endswith(b"\n"):
            return
        frame = bytes(self.pending).strip()
        self.pending.clear()
        if not frame:
            return
        wire,_,auth = frame.partition(b"!")
        body,check = wire.split(b"*")
        assert check == f"{crc(body):04X}".encode()
        prefix,cmd,*args = body.decode().split()
        self.sent.append(cmd)
        direction = b"<"
        if cmd == "K":
            assert not auth
            self.epoch += 1
            proof = f"BT1 {args[0]} {self.boot} {self.epoch:08X} ABCD1234 5640"
            self.link = blake2s(proof.encode(),key=SECRET).digest()
            direction = b"="
            result = "OK " + proof
        else:
            if self.link:
                assert auth == tag(self.link,b">",wire)
            else:
                assert cmd == "H"
            if cmd == "J":
                if args[0]=="9":
                    assert int(args[1]) == crc(self.cfg)
                    self.armed = True
                if args[0]=="12":
                    self.armed = False
                self.clock+=80
                fields = [self.clock,0,42,0,22750,0,90,0,0,0,1,154,99,20,3,0,0,0,245,1,0,0,
                          1,1,int(self.armed),0,5,2,8,72,120,0,0,2,9,2,crc(self.cfg),66,3218,20639,
                          0,15,19,1,0,4,25,0,65535,2,80,75,79,72,22802,0,1,0,65510,720,720,32768]
                if self.bad:
                    fields[12]=101
                result = "OK "+pack(">62H",*fields).hex().upper()
            else:
                result = self.answer(cmd,*args)
        raw = f"{prefix} {result.upper()}".encode()
        wire = raw+f"*{crc(raw):04X}".encode()
        if self.link and not self.plain:
            mac = tag(self.link,direction,wire)
            if self.tamper:
                mac = mac[:-1]+(b"B" if mac[-1:]==b"A" else b"A")
            wire += b"!"+mac
        self.buffer.extend(wire+b"\n")


@pytest.fixture
def bt(tmp_path,monkeypatch):
    monkeypatch.setenv("LOOPTRIAL_HOME",str(tmp_path/"lab"))
    key=tmp_path/"private-file.key"
    key.write_bytes(SECRET)
    monkeypatch.setenv("LOOPTRIAL_CAR_KEY",str(key))
    dev=Peripheral()

    async def scan(**kw):
        return {"x":(SimpleNamespace(name="BD-BT26",address="00"),SimpleNamespace(local_name="BD-BT26"))}

    class GATT:
        def __init__(self,*args,**kwargs):
            dev.connections+=1
            self.services=self
            self.is_connected=True
        async def __aenter__(self): return self
        async def __aexit__(self,*args):
            self.is_connected=False
            dev.ended=True
            dev.link=None
        def get_service(self,uuid): return self
        def get_characteristic(self,uuid):
            return SimpleNamespace(properties=["write-without-response"] if "ffe2" in uuid else ["notify"])
        async def start_notify(self,characteristic,handler): self.callback=handler
        async def write_gatt_char(self,char,data,response):
            assert not response and len(data)<=20
            dev.write(data)
            while dev.buffer:
                self.callback(None,dev.buffer[:13])
                del dev.buffer[:13]
    monkeypatch.setattr(bleak.BleakScanner,"discover",scan)
    monkeypatch.setattr(bleak,"BleakClient",GATT)
    return dev


def test_bt1_one_link_signatures_and_no_background_renewal(bt,monkeypatch):
    session=live.LiveSession(polling=False)
    monkeypatch.setattr(engine,"runtime",session)
    try:
        status=api.call("connect",{"uri":BLE})
        assert status["info"]["radio_authenticated"]
        reply=api.call("apply_parameters",{"uri":BLE,"values":{"speed":72}})
        assert reply["verified"]["speed"]==72
        check=engine.car_panel(BLE)
        assert check["actual_l"]==-1 and check["error"]==-6 and check["turn"]==-26
        assert check["lap_s"]==113.75 and check["best_s"]==114.01
        pending=api.call("car_panel",dict(uri=BLE,action="stage",values=[120,8,900],expected_crc=crc(bt.cfg)))
        assert pending["armed"] and pending["best"]==72
        n=len(bt.sent)
        row=session.board.telemetry()[0]
        assert row["imu"]==0 and row["target_l"]==7.2
        assert session.board.telemetry()==[] and len(bt.sent)==n
        assert not session.snapshot()["info"]["writable"]
        assert engine.car_panel(BLE,"beat")["armed"]
        assert not engine.car_panel(BLE,"stop")["armed"]
        run=engine.run_experiment(BLE,"last_run")
        assert run["status"]=="completed" and run["segment"]==2
        assert engine.review(run["id"])["segment"]==2
        assert bt.max_chunk==20 and bt.connections==1 and bt.epoch==1
        text=json.dumps([status,reply,check,session.snapshot(),run])
        assert SECRET.hex() not in text and "private-file.key" not in text and "ABCD1234" not in text
        session.board._last_signed-=7
        assert engine.car_panel(BLE)["frame"]==90 and bt.epoch==2
        bt.boot="F0"*16
        session.board._last_signed-=7
        with pytest.raises(HardwareError,match="restarted"):
            engine.car_panel(BLE)
    finally:
        session.close()
    assert bt.ended


@pytest.mark.parametrize("fault",["wrong","tamper","plain","bad","key","missing"])
def test_never_downgrade(bt,monkeypatch,tmp_path,fault):
    if fault in ("key","missing","wrong"):
        p=tmp_path/"bad"
        monkeypatch.setenv("LOOPTRIAL_CAR_KEY",str(p))
        if fault!="missing":
            p.write_bytes(bytes(reversed(SECRET)) if fault=="wrong" else b"invalid")
    else:
        setattr(bt,fault,True)
    with pytest.raises(HardwareError):
        engine.car_panel(BLE)
    assert "W" not in bt.sent and not bt.armed
    assert not bt.connections or bt.ended


def test_panel_contract_and_no_transient_leases(bt):
    for action,values in [("start",[]),("save",[]),("view",[1]),("wiring",[True]),("pulse",[-1]),
                          ("pulse",[65536]),("pulse",[1.2])]:
        with pytest.raises(ValueError):
            engine.car_panel(BLE,action,values)
    with pytest.raises(engine.Problem,match="persistent"):
        engine.car_panel(BLE,"stage",[67,4,900])
    assert not bt.connections and not bt.sent
    assert radio.mac(SECRET,b">",b"abc")==tag(SECRET,b">",b"abc")
