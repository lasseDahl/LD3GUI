"""Registerkart (hentet fra ressursene R7682075 / R7682076 i KluizPCTool.exe)."""
from __future__ import annotations

import gzip
import json
import pathlib
import re
import struct

HERE = pathlib.Path(__file__).parent
MODULES = ("R7682075", "R7682076")
INT = {"u8": (1, False), "s8": (1, True), "u16": (2, False), "s16": (2, True),
       "u32": (4, False), "s32": (4, True)}


class Reg(dict):
    @property
    def nbytes(self) -> int:
        return max(1, (self["sb"] + self["bc"] + 7) // 8)

    @property
    def is_bitfield(self) -> bool:
        return self["sb"] != 0 or self["bc"] % 8 != 0 or self["bc"] < self.nbytes * 8


class RegisterMap:
    def __init__(self, module: str):
        if module not in MODULES:
            raise ValueError(module)
        self.module = module
        with gzip.open(HERE / f"regs_{module}.json.gz", "rt", encoding="utf-8") as fh:
            self.regs = [Reg(e) for e in json.load(fh)]
        self.by_path = {r["p"]: r for r in self.regs}

    def get(self, path: str):
        return self.by_path.get(path)

    def search(self, text: str, limit: int = 400):
        words = text.lower().split()
        hits = [r for r in self.regs if all(w in r["p"].lower() for w in words)]
        return hits[:limit]

    def group(self, name: str):
        return [r for r in self.regs if r["p"].split(".")[0] == name]


# Skalering som originalprogrammet bruker for visning av statusverdier.
def scale_for(path: str):
    n = path.split(".")[-1]
    if n == "P12VInputVoltage":
        return 1000.0, "V"
    if "Temperature" in n:
        return 100.0, "°C"
    if "Voltage" in n:
        return 100.0, "V"
    if "Current" in n:
        return 1000.0, "A"
    if "PowerDissipation" in n:
        return 100.0, "W"
    return 1.0, ""


def decode_value(reg: Reg, raw: bytes):
    t = reg.get("t")
    if t in INT and not reg.is_bitfield:
        size, signed = INT[t]
        return int.from_bytes(raw[:size], "little", signed=signed)
    if t == "char":
        return raw.rstrip(b"\x00").decode("ascii", "replace")
    v = int.from_bytes(raw, "little")
    if reg.is_bitfield:
        v = (v >> reg["sb"]) & ((1 << reg["bc"]) - 1)
    return v


def encode_value(reg: Reg, value: int, current: bytes | None = None) -> bytes:
    n = reg.nbytes
    if reg.is_bitfield:
        cur = int.from_bytes(current if current is not None else bytes(n), "little")
        mask = ((1 << reg["bc"]) - 1) << reg["sb"]
        cur = (cur & ~mask) | ((int(value) << reg["sb"]) & mask)
        return cur.to_bytes(n, "little")
    signed = INT.get(reg.get("t"), (n, False))[1]
    return int(value).to_bytes(n, "little", signed=signed)
