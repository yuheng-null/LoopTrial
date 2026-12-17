"""Optional BT1 authenticated envelopes for a user's locally paired CarCheck.

The key is a local file. It never enters a URI, session descriptor, browser
response, MCP argument or run record. This authenticates, but does not encrypt.
"""
from __future__ import annotations

from hashlib import blake2s
from hmac import compare_digest
import os
from pathlib import Path
import re
import secrets
from struct import Struct

from .hardware import HardwareError


def local_key():
    path = os.environ.get("LOOPTRIAL_CAR_KEY")
    if not path:
        return None
    try:
        with Path(path).open("rb") as f:
            data = f.read(33)
    except OSError:
        raise HardwareError("pairing_key", "Local CarCheck key unavailable. Use the matching private kit.") from None
    if len(data) != 32 or len(set(data)) < 2:
        raise HardwareError("pairing_key", "Expected the original 32-byte CarCheck key.")
    return data


def mac(key, direction, wire):
    return blake2s(direction+wire, key=key).digest()[:16].hex().upper().encode("ascii")


def verify(key, direction, wire, tag):
    if not compare_digest(mac(key, direction, wire), tag):
        raise HardwareError("unauthenticated", "CarCheck reply authentication failed. Check the vehicle and paired firmware.",
                            state_unknown=True)


def challenge():
    return secrets.token_hex(16).upper()


def accept(key, nonce, hello, fields, wire, tag, previous_boot):
    if (len(fields) != 6 or fields[:2] != ["BT1", nonce] or fields[4:] != [hello[4], hello[3]]
            or not re.fullmatch("[A-F0-9]{32}", fields[2]) or not re.fullmatch("[A-F0-9]{8}", fields[3])):
        raise HardwareError("wrong_device", "Expected the paired CarCheck BT1 handshake.", state_unknown=True)
    new = blake2s(" ".join(fields).encode("ascii"), key=key).digest()
    verify(new, b"=", wire, tag)
    if previous_boot and previous_boot != fields[2]:
        raise HardwareError("device_reset", "Vehicle restarted. Check the wheels before the next drive.", state_unknown=True)
    return new, fields[2]


# Only local physical keys can move a stationary vehicle or commit Flash.
OPS = {"inspect": 0, "lift": 1, "align": 2, "roll": 3, "save_page": 4, "home": 5,
       "view": 6, "wiring": 7, "pulse": 8, "stage": 9, "beat": 10, "next": 11,
       "stop": 12, "exposure": 13, "align_page": 14}
ARITY = (0,0,0,0,0,0,3,1,1,3,0,2,0,1,0)
PAGES = ["drive","lift","align","link","save","roll"]
EVENTS = ["idle","scale_ok","scale_failed","saved","full","foreign","flash_failed",
          "aligned","align_failed","view_failed","scale_cancelled"]
VERDICTS = ["checking","faster","at_limit","budget","variable","no_gain","margin","disqualified"]
FLAGS = ["geometry","edge","quality","pwm","frame","transition","guidance","speed"]
WORDS = ("tick token lap_ticks frame mode stop road error quality age_ms verified pending page "
         "rolling quiet available boot event dirty guarded armed running gates laps max_laps speed "
         "ceiling pending_speed finishing confirmed rows sections config_crc lap_speed first_mm second_mm "
         "flags error_p95 peak weak_pm rail_pm edge_pm max_age uncertain actual_l actual_r pwm_l pwm_r "
         "proposal best best_ticks best_high verdict risk_ticks turn goal_l goal_r gyro_z").split()
PACK = Struct(">62H")


def arguments(action, args):
    if not isinstance(action,str) or action not in OPS:
        raise ValueError("Unknown CarCheck panel operation.")
    code = OPS[action]
    if args is None:
        args = []
    if not isinstance(args,list) or len(args)!=ARITY[code] or any(type(a) is not int or not 0<=a<=65535 for a in args):
        raise ValueError(f"Expected {ARITY[code]} unsigned integers for {action}.")
    return code, args


def parse(raw):
    words = PACK.unpack(raw)
    vals = [words[i] + (words[i+1]<<16) for i in range(0,8,2)] + list(words[8:])
    d = dict(zip(WORDS, vals, strict=True))
    d["best_ticks"] += d.pop("best_high")<<16
    d["best_s"] = d["best_ticks"]/200
    d["error"] -= 160
    for k in ("actual_l","actual_r","turn","gyro_z"):
        if d[k]>=32768:
            d[k]-=65536
    if (d["mode"]>5 or d["road"]>3 or d["verified"]>3 or d["page"]>=30 or d["event"]>=len(EVENTS)
            or d["quality"]>100 or abs(d["error"])>160 or d["flags"]>255 or d["laps"]>24
            or d["speed"]>600 or d["max_laps"]>24 or d["rows"]>1802
            or any(d[k]>1 for k in ("available","dirty","guarded","armed","running","finishing","uncertain"))):
        raise HardwareError("bad_frame", "Invalid BT1 panel state.")
    if d["verdict"] >= len(VERDICTS) or max(d["best"], d["proposal"], d["ceiling"]) > 600:
        raise HardwareError("bad_frame","Invalid BT1 verdict.")
    d["verdict_name"] = VERDICTS[d["verdict"]]
    d["lap_s"] = d["lap_ticks"]/200
    d["page_name"] = PAGES[d["page"]] if d["page"]<6 else "setting_"+str(d["page"]-5)
    d["event_name"] = EVENTS[d["event"]]
    d["warnings"] = [name for i,name in enumerate(FLAGS) if d["flags"] & (1<<i)]
    return d
