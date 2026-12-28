"""Feil/varsel (EW) og kanalkonfigurasjon ("Configuration"-seksjonen).

Utledet fra KluizPCTool.exe (FormBoardKluizPeltierDriverEW/-GeneralEW/-Configuration) og firmwarekilden:

* EwConfiguration[i] (10 byte per post, fra 0x50000): Function(u8), Enable(u8), og fire s16-terskler
  (lav feil, lav varsel, høy varsel, høy feil). Post i hører til Parameters[i].
  Enable-bit: 0x01 lav feil, 0x02 lav varsel, 0x04 høy varsel, 0x08 høy feil. Function = 0: posten er ikke i bruk.
  Originalen skriver/leser 12 poster (120 byte) per kanal og 10 poster til slutt (generelt).
* Internals.ActualEwFlags[i]: bit0 lav feil, 1 lav varsel, 2 høy varsel, 3 høy feil, 6 kortslutning, 7 åpen krets.
* Å skrive til Configuration får firmwaren til å kalle ProcessConfigUpdate() og sette FPGAinitNeeded.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import re
import struct
from collections import OrderedDict
from dataclasses import asdict, dataclass
from typing import Optional

from .protocol import BoardLink, ProtocolError
from .regmap import RegisterMap, decode_value, encode_value


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- EW: skalering
ANALOG_MULT = (1.0, 10.0, 100.0, 1000.0, 0.1, 0.01, 0.001, 0.0001)   # FormMain.AnalogMultiplier
ANALOG_DEC = (0, 0, 0, 0, 1, 2, 2, 2)                                # desimaler i FormMain.AnalogFormat (F0/F1/F2)
EW_BITS = (("Lav feil", 0x01), ("Lav varsel", 0x02), ("Høy varsel", 0x04), ("Høy feil", 0x08))
EW_BLOCKS = ((0, 12), (12, 12), (24, 12), (36, 12), (48, 10))        # (første post, antall) som i originalen
EW_SIZE = 10
FLAG_TEXT = ((0x80, "ÅPEN KRETS"), (0x40, "KORTSLUTNING"), (0x08, "HØY FEIL"), (0x01, "LAV FEIL"),
             (0x04, "HØY VARSEL"), (0x02, "LAV VARSEL"))


def ew_scale(function: int) -> tuple[float, int]:
    """(multiplikator, desimaler): fysisk verdi = rå s16 * multiplikator. Samme regel som originalen."""
    kind, idx = function & 0x0F, (function >> 4) & 7
    if kind in (1, 5, 8):
        return 0.01, 2
    if kind in (2, 6, 7, 10, 11):
        return ANALOG_MULT[idx], ANALOG_DEC[idx]
    return 1.0, 0                                     # 3, 4, 9 og ukjente: rå heltall


def ew_format(raw: int, function: int) -> str:
    mult, dec = ew_scale(function)
    return f"{raw * mult:.{dec}f}"


def ew_parse(text: str, function: int, raw_mode: bool = False) -> int:
    t = text.strip().replace(",", ".")
    if raw_mode:
        raw = int(float(t)) if re.fullmatch(r"[-+]?\d+(\.0+)?", t) else int(t, 0)
    else:
        raw = round(float(t) / ew_scale(function)[0])
    if not -32768 <= raw <= 32767:
        raise ValueError(f"{text!r} gir {raw}, utenfor s16 (-32768…32767)")
    return raw


# ---------------------------------------------------------------- enheter fra registerbeskrivelser
_UNIT_RE = re.compile(r"(?P<u>Ampere|Voltage|Volt|ohm|Celsius|Celcius|Percent)\b[^.]*?\bx\s*(?P<n>\d+)", re.I)
_UNIT_SYM = {"ampere": "A", "voltage": "V", "volt": "V", "ohm": "Ω", "celsius": "°C", "celcius": "°C", "percent": "%"}


def unit_info(desc: str):
    """(symbol, divisor, desimaler) fra beskrivelser som «Ampere x 1000» – ellers None."""
    m = _UNIT_RE.search(desc or "")
    if not m:
        return None
    n = int(m.group("n"))
    if n < 1:
        return None
    return _UNIT_SYM[m.group("u").lower()], n, len(str(n)) - 1


def unit_text(desc: str) -> str:
    """Kort enhetstekst til visning, også når verdien er rå (f.eks. «Ohm», «kiloOhm»)."""
    ui = unit_info(desc)
    if ui:
        return ui[0]
    m = re.search(r"unit is (kilo)?ohm", desc or "", re.I)
    return ("kΩ" if m and m.group(1) else "Ω") if m else ""


# ---------------------------------------------------------------- EW-poster
@dataclass
class EwEntry:
    index: int
    name: str
    desc: str
    function: int
    enable: int
    low_err: int
    low_warn: int
    high_warn: int
    high_err: int

    @property
    def thresholds(self) -> list[int]:
        return [self.low_err, self.low_warn, self.high_warn, self.high_err]

    @property
    def used(self) -> bool:
        return self.function != 0

    def to_bytes(self) -> bytes:
        return struct.pack("<BBhhhh", self.function, self.enable, *self.thresholds)

    @staticmethod
    def from_bytes(index: int, name: str, desc: str, b: bytes) -> "EwEntry":
        f, e, le, lw, hw, he = struct.unpack("<BBhhhh", b[:EW_SIZE])
        return EwEntry(index, name, desc, f, e, le, lw, hw, he)

    def scale_mismatch(self) -> Optional[str]:
        """Advarsel hvis Function antyder en annen skala enn registerkartet for parameteren."""
        ui = unit_info(self.desc)
        if ui is None or not self.used:
            return None
        expected = 1.0 / ui[1]
        got = ew_scale(self.function)[0]
        if abs(got / expected - 1.0) > 1e-6:
            return f"Function 0x{self.function:02X} gir skala ×{got:g}, registerkartet sier ×{expected:g} ({ui[0]})"
        return None


def flag_text(flags: int) -> str:
    hits = [t for bit, t in FLAG_TEXT if flags & bit]
    return ", ".join(hits) if hits else "OK"


def ew_order_warnings(e: EwEntry) -> list[str]:
    """Terskler som er slått på bør vokse: lav feil ≤ lav varsel ≤ høy varsel ≤ høy feil."""
    vals = [(name, v) for (name, bit), v in zip(EW_BITS, e.thresholds) if e.enable & bit]
    return [f"{a[0]} ({a[1]}) er større enn {b[0]} ({b[1]})" for a, b in zip(vals, vals[1:]) if a[1] > b[1]]


class EwConfig:
    def __init__(self, link: BoardLink, rm: RegisterMap):
        self.link, self.rm = link, rm
        fn = sorted((r for r in rm.regs if re.fullmatch(r"EwConfiguration\[\d+\]\.Function", r["p"])),
                    key=lambda r: r["a"])
        if not fn:
            raise ConfigError("registerkartet har ingen EwConfiguration")
        self.n, self.base = len(fn), fn[0]["a"]
        for i, r in enumerate(fn):
            if r["a"] != self.base + EW_SIZE * i:
                raise ConfigError("EwConfiguration er ikke sammenhengende i registerkartet")
        self.params = sorted(rm.group("Parameters"), key=lambda r: r["a"])[: self.n]
        self.blocks = [(f, min(c, self.n - f)) for f, c in EW_BLOCKS if f < self.n]
        f0 = rm.get("Internals.ActualEwFlags[0]")
        self.flag_addr = f0["a"] if f0 else None

    def name(self, i: int) -> str:
        return self.params[i]["p"].split(".", 1)[1] if i < len(self.params) else f"EW{i}"

    def _entries(self, first: int, data: bytes) -> list[EwEntry]:
        out = []
        for k in range(len(data) // EW_SIZE):
            i = first + k
            p = self.params[i] if i < len(self.params) else {"d": ""}
            out.append(EwEntry.from_bytes(i, self.name(i), p.get("d") or "", data[k * EW_SIZE:(k + 1) * EW_SIZE]))
        return out

    def read_all(self) -> list[EwEntry]:
        out: list[EwEntry] = []
        for first, count in self.blocks:
            out += self._entries(first, self.link.read(self.base + EW_SIZE * first, EW_SIZE * count))
        return out

    def read_status(self) -> tuple[list[int], list[int]]:
        """(måleverdier fra Parameters som s16, aktive EW-flagg)."""
        live_raw = self.link.read(self.params[0]["a"], 2 * self.n)
        live = list(struct.unpack(f"<{self.n}h", live_raw))
        flags = list(self.link.read(self.flag_addr, self.n)) if self.flag_addr is not None else [0] * self.n
        return live, flags

    def write_changes(self, changed: list[EwEntry]) -> list[EwEntry]:
        """Skriver hele blokker (som originalen), men bare med endringene lagt inn i en ferskt lest blokk."""
        by_block: dict[tuple[int, int], list[EwEntry]] = {}
        for e in changed:
            blk = next(b for b in self.blocks if b[0] <= e.index < b[0] + b[1])
            by_block.setdefault(blk, []).append(e)
        for (first, count), items in by_block.items():
            addr = self.base + EW_SIZE * first
            data = bytearray(self.link.read(addr, EW_SIZE * count))
            for e in items:
                o = (e.index - first) * EW_SIZE
                data[o:o + EW_SIZE] = e.to_bytes()
            ack = self.link.write(addr, bytes(data))
            if len(ack) != 8 or ack[7] != 1:
                raise ConfigError(f"kortet avviste skrivingen av blokk {first}–{first + count - 1}")
            back = self.link.read(addr, EW_SIZE * count)
            if back != bytes(data):
                raise ConfigError(f"blokk {first}–{first + count - 1} stemmer ikke etter skriving")
        return self.read_all()


# ---------------------------------------------------------------- Configuration
@dataclass
class CfgField:
    reg: dict
    group: str
    label: str
    desc: str
    unit: str
    divisor: int          # 1 = vis rått
    decimals: int
    is_limit: bool
    is_spare: bool
    note: str = ""

    @property
    def path(self) -> str:
        return self.reg["p"]

    @property
    def nbytes(self) -> int:
        return max(1, (self.reg["sb"] + self.reg["bc"] + 7) // 8)

    def raw_text(self, raw: int) -> str:
        return f"0x{raw & ((1 << (8 * self.nbytes)) - 1):X}" if self.is_hex else str(raw)

    @property
    def is_hex(self) -> bool:
        return self.label.endswith(("PowerSupplyModes", "SSI_DriverModes"))

    def to_text(self, raw: int) -> str:
        if self.divisor > 1:
            return f"{raw / self.divisor:.{self.decimals}f}"
        return self.raw_text(raw)

    def parse(self, text: str) -> int:
        t = text.strip().replace(",", ".")
        raw = round(float(t) * self.divisor) if self.divisor > 1 else int(t, 0)
        bits = 8 * self.nbytes
        t_ = self.reg.get("t") or ""
        lo, hi = (-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if t_.startswith("s") else (0, (1 << bits) - 1)
        if self.is_hex and raw < 0:
            raise ValueError("negativ verdi er ikke gyldig her")
        if not lo <= raw <= hi:
            raise ValueError(f"{text!r} gir {raw}, utenfor {lo}…{hi}")
        return raw


_LIMIT_RE = re.compile(r"limit|stepsize|rampup|dvdt|protectionlevel|vdrop|tolerance", re.I)


def decode_modes(label: str, raw: int) -> str:
    if label.endswith("PowerSupplyModes"):
        mode = {0: "CV (konstant spenning)", 1: "CC (konstant strøm)", 2: "CT (konstant temperatur)"}.get(raw & 0xFF, "ukjent modus")
        return mode + (", ladestrøm-modus (0xCC) – krever MasterChannelMapping" if (raw >> 8) & 0xFF == 0xCC else "")
    if label.endswith("SSI_DriverModes"):
        bits = [t for b, t in ((0, "automatisk spenningssporing"), (2, "spenning fra PowerLevel/SSI"),
                               (5, "strømkompensasjon/-begrensning")) if raw >> b & 1]
        return ", ".join(bits) or "ingen biter satt"
    return ""


class ConfigEditor:
    """Generisk editor for «Configuration»-seksjonen, bygget fra registerkartet."""

    def __init__(self, link: BoardLink, rm: RegisterMap):
        self.link, self.rm = link, rm
        self.groups: "OrderedDict[str, list[CfgField]]" = OrderedDict()
        regs = [r for r in rm.regs if r["p"].startswith("Configuration.") and r["rw"] != "R"]
        for r in sorted(regs, key=lambda x: (x["a"], x["sb"])):
            parts = r["p"].split(".")
            m = re.fullmatch(r"DrvChanConfig\[(\d+)\]", parts[1])
            group = f"Kanal {int(m.group(1)) + 1}" if m else "Generelt"
            label = ".".join(parts[2:]) if m else ".".join(parts[1:])
            desc = (r.get("d") or "").replace("\n", " ")
            ui = unit_info(desc)
            note = ""
            if ui and "voltage" in label.lower() and ui[0] == "A" or ui and "current" in label.lower() and ui[0] == "V":
                ui, note = None, "enheten i registerkartet passer ikke til navnet – vist rått"
            sym, div, dec = ui if ui else (unit_text(desc), 1, 0)
            self.groups.setdefault(group, []).append(CfgField(
                r, group, label, desc, sym, div, dec, bool(_LIMIT_RE.search(label)), "spare" in label.lower(), note))
        self.groups = OrderedDict(sorted(self.groups.items(), key=lambda kv: (kv[0] == "Generelt", kv[0])))
        f = rm.get("Control_Request.MainOnOff")
        self.main_addr = f["a"] if f else None

    def clusters(self, group: str) -> list[tuple[int, int]]:
        """Sammenhengende adresseområder (start, slutt) for en gruppe."""
        spans = sorted((f.reg["a"], f.reg["a"] + f.nbytes) for f in self.groups[group])
        out: list[list[int]] = []
        for a, b in spans:
            if out and a <= out[-1][1]:
                out[-1][1] = max(out[-1][1], b)
            else:
                out.append([a, b])
        return [(a, b) for a, b in out]

    def read_group(self, group: str) -> dict[str, int]:
        buf = {a: self.link.read(a, b - a) for a, b in self.clusters(group)}
        vals = {}
        for f in self.groups[group]:
            for (a, b), data in zip(self.clusters(group), buf.values()):
                if a <= f.reg["a"] < b:
                    off = f.reg["a"] - a
                    vals[f.path] = decode_value(f.reg, data[off:off + f.nbytes])
        return vals

    def outputs_on(self) -> bool:
        return bool(self.main_addr is not None and self.link.read(self.main_addr, 1)[0])

    def write_group(self, group: str, changes: dict[str, int]) -> dict[str, int]:
        fields = {f.path: f for f in self.groups[group]}
        for a, b in self.clusters(group):
            items = [fields[p] for p in changes if a <= fields[p].reg["a"] < b]
            if not items:
                continue
            data = bytearray(self.link.read(a, b - a))
            for f in items:
                off = f.reg["a"] - a
                data[off:off + f.nbytes] = encode_value(f.reg, changes[f.path], bytes(data[off:off + f.nbytes]))
            ack = self.link.write(a, bytes(data))
            if len(ack) != 8 or ack[7] != 1:
                raise ConfigError(f"kortet avviste skrivingen til 0x{a:X}")
            if self.link.read(a, b - a) != bytes(data):
                raise ConfigError(f"området 0x{a:X} stemmer ikke etter skriving")
        return self.read_group(group)


# ---------------------------------------------------------------- sikkerhetskopi
def save_backup(kind: str, payload, directory: Optional[pathlib.Path] = None) -> pathlib.Path:
    d = directory or pathlib.Path.home() / ".kluizdriver" / "backup"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{kind}_{datetime.datetime.now():%Y%m%d_%H%M%S}.json"
    p.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    return p


def ew_backup_payload(entries: list[EwEntry]) -> list[dict]:
    return [asdict(e) for e in entries]
