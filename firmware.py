"""Firmware-oppdatering for MCU og FPGA.

Utledet fra KluizPCTool.exe (FormBoardIAPInterface og FormBoardIAPFpgaInterface).
Kommandoene bruker samme ramme som resten (se protocol.py), men MCU-kommandoene er rå
nyttelaster (0xFD = modus, 0x55 = flash) og FPGA bruker vanlig registerlesing/-skriving.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional

from .protocol import BoardLink, ProtocolError


class FirmwareError(Exception):
    pass


# ------------------------------------------------------------------ CRC16
def _make_table(poly: int):
    table = []
    for i in range(256):
        crc, c = 0, (i << 8) & 0xFFFF
        for _ in range(8):
            crc = ((crc << 1) ^ poly) & 0xFFFF if (crc ^ c) & 0x8000 else (crc << 1) & 0xFFFF
            c = (c << 1) & 0xFFFF
        table.append(crc)
    return table


_TABLE = _make_table(0x8005)


def crc16(data, start: int = 0, end: Optional[int] = None, init: int = 0xFFFF) -> int:
    """CRC16, polynom 0x8005, ikke reflektert. `end` er inklusiv (som i originalen)."""
    if end is None:
        end = len(data) - 1
    crc = init
    for i in range(start, end + 1):
        crc = ((crc << 8) ^ _TABLE[((crc >> 8) ^ data[i]) & 0xFF]) & 0xFFFF
    return crc


# ------------------------------------------------------------------ MCU-fil og header
HEADER_LEN = 112
MODE_NAMES = {0: "Boot", 1: "Run", 2: "Bootloader"}


def _be(b: bytes) -> int:
    return int.from_bytes(b, "big")


@dataclass
class McuHeader:
    length: int
    image_type: int            # 0x00 = Run-bilde, 0x01 = Boot-bilde
    binary_length: int
    checksum: int
    version: tuple
    crc16: int
    extension: int             # 0x01 eller 0x02
    file_id: str
    module_id: str
    flash_size: int
    sector_size: int
    total_sectors: int
    alignment: int
    size: int
    header_address: int
    code_address: int
    first_sector: int
    num_sectors: int

    def missing(self) -> list[str]:
        bad = []
        for name in ("header_address", "code_address", "alignment"):
            if getattr(self, name) == 0xFFFFFFFF:
                bad.append(name)
        for name in ("first_sector", "num_sectors"):
            if getattr(self, name) == 0xFFFF:
                bad.append(name)
        if self.extension not in (1, 2):
            bad.append("extension")
        return bad


def parse_header(img) -> McuHeader:
    if len(img) < HEADER_LEN:
        raise FirmwareError("filen er for kort til å ha en header")
    txt = lambda b: bytes(b).split(b"\x00")[0].decode("utf-8", "replace")  # noqa: E731
    return McuHeader(
        length=img[0], image_type=img[1], binary_length=_be(img[2:6]), checksum=_be(img[6:10]),
        version=(img[10], img[11], img[12]), crc16=_be(img[13:15]), extension=img[15],
        file_id=txt(img[16:48]), module_id=txt(img[48:80]), flash_size=_be(img[80:84]),
        sector_size=_be(img[84:88]), total_sectors=_be(img[88:92]), alignment=_be(img[92:96]),
        size=_be(img[96:100]), header_address=_be(img[100:104]), code_address=_be(img[104:108]),
        first_sector=_be(img[108:110]), num_sectors=_be(img[110:112]))


def file_version_text(img) -> str:
    """Versjonsstreng, byggedato og -tid fra headersiden (offset 0x100/0x110/0x120)."""
    s = lambda o: bytes(img[o:o + 16]).split(b"\x00")[0].decode("ascii", "replace")  # noqa: E731
    return f"{s(0x100)} ({s(0x110)} {s(0x120)})"


def parse_srec(text: str) -> bytearray:
    """Motorola S-record (S1/S2/S3) -> sammenhengende bilde fra laveste adresse (hull = 0xFF)."""
    mem: dict[int, int] = {}
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line[0] != "S":
            continue
        kind = line[1]
        if kind not in "123":
            continue
        raw = bytes.fromhex(line[2:])
        count, body = raw[0], raw[1:]
        if len(body) != count or ((~(sum(raw[:-1]) & 0xFF)) & 0xFF) != raw[-1]:
            raise FirmwareError(f"S-record linje {n}: feil lengde eller sjekksum")
        alen = {"1": 2, "2": 3, "3": 4}[kind]
        addr = int.from_bytes(body[:alen], "big")
        for i, b in enumerate(body[alen:-1]):
            mem[addr + i] = b
    if not mem:
        raise FirmwareError("ingen data i S-record-filen")
    lo, hi = min(mem), max(mem)
    return bytearray(mem.get(a, 0xFF) for a in range(lo, hi + 1))


def load_mcu_image(path: str) -> bytearray:
    if path.lower().endswith(".srec"):
        with open(path, "r", encoding="ascii", errors="replace") as fh:
            return parse_srec(fh.read())
    with open(path, "rb") as fh:
        return bytearray(fh.read())


def finalize_header(img: bytearray) -> bytearray:
    """Samme som «Create header» i originalen: regner ut lengde, sjekksum og CRC16 på nytt."""
    img = bytearray(img)
    h = parse_header(img)
    if h.missing():
        raise FirmwareError("header-felt mangler: " + ", ".join(h.missing()))
    img[0] = 0x30
    low = h.file_id.lower()
    if "boot" in low:
        img[1] = 0x01
    elif "run" in low:
        img[1] = 0x00
    align = h.alignment
    if align in (0, 0xFFFFFFFF):
        align = 8
        img[92:96] = align.to_bytes(4, "big")
    if h.header_address % align:
        raise FirmwareError("ugyldig header-adresse (ikke på alignment)")
    size = len(img)
    if h.extension != 2:
        rem = (h.header_address + size) % align
        if rem > 0:
            size += rem            # samme oppførsel som originalen
    if size > len(img):
        img.extend(b"\xFF" * (size - len(img)))
    img[2:6] = size.to_bytes(4, "big")
    code_off = h.code_address - h.header_address
    if code_off < 0 or code_off >= size:
        raise FirmwareError("code address ligger utenfor filen")
    img[6:10] = (sum(img[code_off:size]) & 0xFFFFFFFF).to_bytes(4, "big")
    img[13:15] = crc16(img, code_off, size - 1, 0xFFFF).to_bytes(2, "big")
    return img


# ------------------------------------------------------------------ felles
class _Base:
    def __init__(self, link: BoardLink, log: Callable[[str], None] = print,
                 progress: Optional[Callable[[int, int, str], None]] = None,
                 cancel: Optional[Callable[[], bool]] = None):
        self.link, self.log = link, log
        self.progress = progress or (lambda d, t, s: None)
        self.cancel = cancel or (lambda: False)
        self._lat: list = []

    def _check_cancel(self):
        if self.cancel():
            raise FirmwareError("avbrutt av bruker")


# ------------------------------------------------------------------ MCU
class McuUpdater(_Base):
    SEL_RUN, SEL_BOOT, SEL_NONE = 1, 7, 0
    pause = 0.0            # pause (s) etter hver programmerte blokk
    flash_timeout = None   # ventetid (s) på bekreftelse av slett/programmer; None = linkens standard
    recover = 0            # maks antall automatiske USB-reset/gjenopptakelser under programmering
    skip_ranges: tuple = ()   # byteområder (start, slutt) i bildet som IKKE skal programmeres (blir stående slettet)

    def _deselect(self):
        """Avslutter IAP-valget uten å skjule en feil som allerede er i gang."""
        try:
            self.select(self.SEL_NONE)
        except FirmwareError as e:
            self.log(f"Advarsel: kunne ikke avslutte IAP-valget: {e}")

    def _cmd(self, payload, timeout: Optional[float] = None) -> bytes:
        old = self.link.timeout
        if timeout:
            self.link.timeout = timeout
        try:
            return self.link.transact(bytes(payload))
        except ProtocolError as e:
            raise FirmwareError(str(e)) from e
        finally:
            self.link.timeout = old

    # --- enkeltkommandoer ---
    def get_mode(self) -> int:
        for attempt in (0, 1):
            try:
                r = self.link.transact(bytes([0xFD, 0x01]))
                if len(r) == 3 and r[2] < 2:
                    return r[2]
            except ProtocolError:
                pass
            if attempt == 0:
                self.link.reopen(1.0)
        raise FirmwareError("ugyldig svar på lesing av modus")

    def set_mode(self, mode: int):
        r = self._cmd([0xFD, 0x00, mode])
        if len(r) != 3:
            raise FirmwareError("ugyldig svar på moduskifte")
        if mode < 2 and r[2] != mode:
            raise FirmwareError("moduskifte feilet – "
                                + ("ingen gyldig BOOT-image funnet" if mode == 0
                                   else "ingen gyldig RUN-image funnet"))
        if mode >= 2 and r[2] != 1:
            raise FirmwareError("moduskifte ignorert – ingen gyldig RUN-image funnet")
        self.log(f"Modus satt til {MODE_NAMES.get(mode, mode)}, venter på omstart …")
        self.link.reopen(7.0 if mode == 3 else 2.0)

    def select(self, sel: int):
        r = self._cmd([0x55, 0x02, sel])
        if len(r) != 3 or r[2] != sel:
            raise FirmwareError("IAP select feilet")

    def erase_sector(self, n: int, ext: bool):
        cmd = [0x55, 0x23, (n >> 8) & 0xFF, n & 0xFF] if ext else [0x55, 0x03, n & 0xFF]
        r = self._cmd(cmd, self.flash_timeout)
        if len(r) != 3 or r[2] != 1:
            raise FirmwareError(f"sletting av sektor {n} feilet")

    @staticmethod
    def _addr3(a: int):
        if not 0 <= a <= 0xFFFFFF:
            raise FirmwareError(f"adresse 0x{a:X} er utenfor 24 bit")
        return [(a >> 16) & 0xFF, (a >> 8) & 0xFF, a & 0xFF]

    def program_flash(self, addr: int, data: bytes, ext: bool):
        n = len(data)
        a = self._addr3(addr)
        hdr = ([0x55, 0x24, 0, *a, (n >> 8) & 0xFF, n & 0xFF] if ext
               else [0x55, 0x04, 0, *a, n & 0xFF])   # lengde 256 sendes som 0, som originalen
        r = self._cmd(bytes(hdr) + bytes(data), self.flash_timeout)
        if len(r) != 3 or r[2] != 1:
            raise FirmwareError(f"programmering feilet ved adresse 0x{addr:X}")

    def read_flash(self, addr: int, n: int, ext: bool) -> bytes:
        a = self._addr3(addr)
        cmd = ([0x55, 0x25, 0, *a, (n >> 8) & 0xFF, n & 0xFF] if ext
               else [0x55, 0x05, 0, *a, n & 0xFF])
        r = self._cmd(cmd)
        if len(r) != n + 2:
            raise FirmwareError(f"lesing av flash feilet ved adresse 0x{addr:X}")
        return r[2:]

    def read_crc(self, addr: int, length: int) -> int:
        r = self._cmd([0x55, 0x0E, *addr.to_bytes(4, "big"), *length.to_bytes(4, "big")])
        if len(r) != 4:
            raise FirmwareError("lesing av CRC feilet")
        return r[2] * 256 + r[3]

    def validate(self):
        r = self._cmd([0x55, 0x15])
        self.log(f"Svar på validering: {r.hex(' ')}")
        if len(r) != 3 or r[2] != 1:
            raise FirmwareError(
                f"validering av koden feilet (kortets svar: {r.hex(' ')}; forventet 55 15 01). Etter kortets "
                "firmware (IAP_ProgramValid) avvises valideringen hvis (1) CRC ikke er kjørt i denne IAP-økten, "
                "(2) FileID i flash (0x4010) ikke er lik BOOT_FILE_ID som er kompilert inn i den RUN-firmwaren "
                "som KJØRER på kortet nå, eller (3) skriving av gyldighetsflaggene feiler. Sjekk RUN-versjonen "
                "på kortet («Les versjon») og at BOOT-filen kommer fra samme firmwarepakke.")

    # --- flyter ---
    @staticmethod
    def _sel_for(h: McuHeader) -> int:
        return McuUpdater.SEL_RUN if h.image_type == 0 else McuUpdater.SEL_BOOT

    def _header(self, img) -> McuHeader:
        h = parse_header(img)
        if h.missing():
            raise FirmwareError("header-felt mangler: " + ", ".join(h.missing()))
        return h

    def erase_image(self, img):
        h = self._header(img)
        ext = h.extension == 2
        first, last = h.first_sector, h.first_sector + h.num_sectors - 1
        self.log(f"Sletter sektor {first}–{last} …")
        self.select(self._sel_for(h))
        try:
            for s in range(first, last + 1):
                self._check_cancel()
                self.progress(s - first, last - first + 1, f"Sletter sektor {s}")
                self.erase_sector(s, ext)
        finally:
            self._deselect()
        self.log("Alle sektorer slettet")

    def _wait_alive(self, attempts: int = 3, wait: float = 1.0) -> bool:
        for _ in range(attempts):
            try:
                self.link.transact(bytes([0xFD, 0x01]))
                return True
            except ProtocolError:
                time.sleep(wait)
        return False

    def _diagnose(self):
        link = self.link
        if getattr(link, "_owns", False):
            import os
            self.log(f"Diagnose: portfilen {link.port} finnes: {os.path.exists(link.port)}")
            try:
                from serial.tools import list_ports
                found = any((p.vid, p.pid) == (0x1FC9, 0x0094) for p in list_ports.comports())
                self.log(f"Diagnose: USB-enhet 1fc9:0094 er {'synlig' if found else 'IKKE synlig'} for systemet")
            except Exception:  # noqa: BLE001
                pass
        if self._lat:
            self.log("Diagnose: siste bekreftelsestider (ms): "
                     + ", ".join(f"{t * 1000:.0f}" for t in self._lat[-8:]))

    def _program_chunk(self, idx: int, total: int, addr: int, data: bytes, ext: bool):
        t0 = time.monotonic()
        try:
            self.program_flash(addr, data, ext)
            self._lat.append(time.monotonic() - t0)
            return
        except FirmwareError as first:
            err = first
        where = f"blokk {idx + 1}/{total} ved 0x{addr:X}"
        self.log(f"{where}: {err}")
        self._diagnose()
        if self.recover:                       # raskt ut; program_image tar seg av gjenopprettingen
            exc = FirmwareError(f"{where}: {err}")
            exc.block = idx
            raise exc from err
        self.log("Venter og sjekker om kortet svarer igjen …")
        if not self._wait_alive():
            exc = FirmwareError(f"{where}: {err}. Kortet svarer ikke lenger – det har trolig hengt seg "
                                "eller startet på nytt. Slå strømmen av/på og sjekk «Les modus». "
                                f"For å fortsette: sett «Start ved blokk» til {idx + 1} med "
                                "«Slett blokken først» avhuket.")
            exc.block = idx          # 0-basert; GUI bruker den til å foreslå gjenopptakelse
            raise exc from err
        self.log("Kortet svarer igjen – leser tilbake for å se om blokken ble skrevet …")
        time.sleep(0.5)
        try:
            back = self.read_flash(addr, len(data), ext)
        except FirmwareError as e2:
            raise FirmwareError(f"{where}: {err}. Tilbakelesing feilet også: {e2}") from err
        if back == data:
            self.log(f"{where} ble skrevet riktig (bare bekreftelsen uteble)")
            return
        exc = FirmwareError(f"{where} ble ikke skrevet riktig ({err}). Ingen nytt forsøk er gjort "
                            "for å unngå dobbeltskriving – fortsett med «Slett blokken først» avhuket.")
        exc.block = idx
        raise exc

    def _segments(self, start: int, end: int):
        """Deler [start, end) opp slik at områdene i skip_ranges utelates."""
        segs, pos = [], start
        for a, b in sorted(self.skip_ranges):
            if b <= pos or a >= end:
                continue
            if a > pos:
                segs.append((pos, a))
            pos = max(pos, b)
        if pos < end:
            segs.append((pos, end))
        return segs

    def _recover(self, h: McuHeader, i: int, chunk: int, ext: bool):
        try:
            self.link.usb_reset()
        except ProtocolError as e:
            raise FirmwareError(f"automatisk gjenoppretting feilet: {e}") from e
        time.sleep(0.5)
        self.select(self._sel_for(h))
        self._reerase_block(h, i, chunk, ext)

    def _reerase_block(self, h: McuHeader, block: int, chunk: int, ext: bool):
        """Sletter sektoren(e) til én blokk, slik at en halvskrevet blokk kan skrives på nytt."""
        ss = h.sector_size if h.sector_size not in (0, 0xFFFFFFFF) else 512
        off = block * chunk
        if ss > chunk and off % ss:
            raise FirmwareError(f"sektorstørrelsen ({ss}) er større enn blokken ({chunk}); å slette den "
                                "ville også slette blokker som allerede er skrevet")
        first = (h.header_address + off) // ss
        last = (h.header_address + off + chunk - 1) // ss
        self.log(f"Sletter sektor {first}–{last} (blokk {block + 1}) før programmering …")
        for s in range(first, last + 1):
            self.erase_sector(s, ext)

    def program_image(self, img, start_block: int = 0, reerase_first: bool = False,
                      end_block: Optional[int] = None):
        h = self._header(img)
        ext = h.extension == 2
        chunk = 512 if ext else 256
        total = -(-len(img) // chunk)
        self._lat = []
        if start_block:
            self.log(f"OBS: starter ved blokk {start_block + 1} – tidligere blokker antas ferdig skrevet")
        self.log(f"Programmerer {len(img)} byte ({total} blokker à {chunk}) fra 0x{h.header_address:X} …")
        self.select(self._sel_for(h))
        t_all = time.monotonic()
        try:
            if start_block and reerase_first:
                self._reerase_block(h, start_block, chunk, ext)
            stop = total if not end_block else min(end_block, total)
            i, resets = start_block, 0
            while i < stop:
                off = i * chunk
                self._check_cancel()
                self.progress(off, len(img), f"Programmerer blokk {i + 1}/{total}")
                try:
                    for s, e_ in self._segments(off, min(off + chunk, len(img))):
                        self._program_chunk(i, total, h.header_address + s, bytes(img[s:e_]), ext)
                except FirmwareError as e:
                    if getattr(e, "block", None) is None or resets >= self.recover:
                        raise
                    resets += 1
                    self.log(f"Gjenoppretter ved blokk {i + 1} (USB-reset {resets}/{self.recover}) …")
                    self._recover(h, i, chunk, ext)
                    continue                      # prøv samme blokk på nytt
                lat = self._lat[-1] if self._lat else 0.0
                if i % 10 == 0 or lat > 0.1:
                    self.log(f"  blokk {i + 1}/{total} (0x{h.header_address + off:X}) bekreftet på {lat * 1000:.0f} ms")
                if self.pause:
                    time.sleep(self.pause)
                i += 1
        finally:
            self._deselect()
        if self._lat:
            self.log(f"Bekreftelsestid: snitt {sum(self._lat) / len(self._lat) * 1000:.0f} ms, "
                     f"maks {max(self._lat) * 1000:.0f} ms, totalt {time.monotonic() - t_all:.1f} s")
        self.progress(len(img), len(img), "Programmert")
        self.log("Programmering ferdig")

    def verify_image(self, img) -> list[int]:
        """Leser tilbake og sammenligner. Avvik i byte 112–256 av bildet (headerutvidelsen,
        som originalen ser ut til å hoppe over) rapporteres som advarsel og telles ikke som feil."""
        h = self._header(img)
        ext = h.extension == 2
        chunk = 512 if ext else 128
        errors, warnings = [], []
        self.select(self._sel_for(h))
        try:
            for off in range(0, len(img), chunk):
                self._check_cancel()
                self.progress(off, len(img), "Verifiserer")
                n = min(chunk, len(img) - off)
                got = self.read_flash(h.header_address + off, n, ext)
                for i in range(n):
                    if got[i] != img[off + i]:
                        (warnings if 112 <= off + i <= 256 else errors).append(off + i)
                        if 112 <= off + i <= 256 and len(warnings) <= 8:
                            self.log(f"  byte {off + i}: filen har 0x{img[off + i]:02X}, kortet 0x{got[i]:02X}")
        finally:
            self._deselect()
        if warnings:
            self.log(f"Advarsel: {len(warnings)} avvik i headerutvidelsen (byte 112–256) ignorert")
            self.select(self._sel_for(h))
            try:
                self._dump_marker(h, img)
            finally:
                self._deselect()
        if errors:
            self.log(f"Verifisering feilet ved adresse 0x{h.header_address + errors[0]:X}")
        else:
            self.log("Verifisert uten feil")
        return errors

    @staticmethod
    def check_file_id(new_id: str) -> bytes:
        data = new_id.encode("ascii", "strict") if new_id.isascii() else b""
        if not 1 <= len(data) <= 15 or any(b < 0x21 or b > 0x7E for b in data):
            raise FirmwareError("FileID må være 1–15 synlige ASCII-tegn uten mellomrom")
        return data

    def write_file_id_and_validate(self, img, new_id: str):
        """Skriver KUN header-siden på nytt med en annen FileID (byte 16–31), og kjører så CRC + validering.

        Koden (fra code address og utover) røres ikke, og CRC/sjekksum i headeren gjelder bare koden, så de er
        uendret. Brukes når kortets kjørende RUN forventer en annen BOOT_FILE_ID enn den filen har.
        """
        h = self._header(img)
        id_bytes = self.check_file_id(new_id)
        want_mode = 0 if h.image_type == 0 else 1
        if self.get_mode() != want_mode:
            raise FirmwareError(f"kortet står i feil modus for dette bildet (trenger {MODE_NAMES[want_mode]}); "
                                "bytt modus først")
        ss = h.sector_size if h.sector_size not in (0, 0xFFFFFFFF) else 512
        if h.header_address % 512 or h.header_address % ss:
            raise FirmwareError("headeradressen er ikke på sektorgrense")
        ext = h.extension == 2
        page = bytearray(img[:512])
        old = bytes(page[16:32]).split(b"\x00")[0].decode("ascii", "replace")
        page[16:32] = id_bytes.ljust(16, b"\x00")
        patched = bytearray(img)
        patched[:512] = page
        self.log(f"Skriver header-siden på nytt: FileID {old!r} → {new_id!r}")
        self.select(self._sel_for(h))
        try:
            self.erase_sector(h.header_address // ss, ext)
            self.program_flash(h.header_address, bytes(page), ext)
            back = self.read_flash(h.header_address, 512, ext)
        finally:
            self._deselect()
        bad = [i for i in range(512) if back[i] != page[i] and not 112 <= i <= 256]
        if bad:
            raise FirmwareError(f"header-siden stemmer ikke etter skriving (første avvik i byte {bad[0]})")
        self.log("Header-siden er skrevet og verifisert")
        self.check_crc_and_validate(bytes(patched))
        return bytes(patched)

    def _dump_marker(self, h: McuHeader, img):
        """Skriver ut byte 192–239 fra kortet og filen (området der gyldighetsmarkøren ligger)."""
        try:
            ext = h.extension == 2
            got = self.read_flash(h.header_address + 192, 48, ext)
        except FirmwareError as e:
            self.log(f"Kunne ikke lese markørområdet: {e}"); return
        for o in range(0, 48, 16):
            self.log(f"  byte {192 + o:3d}  kort: {got[o:o + 16].hex(' ')}")
            self.log(f"           fil : {bytes(img[192 + o:208 + o]).hex(' ')}")

    def check_crc_and_validate(self, img):
        h = self._header(img)
        code_off = h.code_address - h.header_address
        size = len(img) - code_off
        self.select(self._sel_for(h))
        try:
            dev = self.read_crc(h.code_address, size)
            self.log(f"CRC fra kortet 0x{dev:04X}, forventet 0x{h.crc16:04X}")
            if dev != h.crc16:
                raise FirmwareError("CRC stemmer ikke – koden valideres ikke")
            try:
                self.validate()
            except FirmwareError:
                self._dump_marker(h, img)
                raise
            self.log("Validering OK")
        finally:
            self._deselect()

    def auto(self, img, verify: bool = False):
        """Samme rekkefølge som «Program automatic» i originalen."""
        img = finalize_header(img)
        h = self._header(img)
        want = 0 if h.image_type == 0 else 1
        self.log(f"Bytter til modus {MODE_NAMES[want]} …")
        self.set_mode(want)
        if self.get_mode() != want:
            raise FirmwareError("kortet gikk ikke i ønsket modus")
        self.erase_image(img)
        self.program_image(img)
        if verify:
            if self.verify_image(img):
                raise FirmwareError("verifisering feilet – koden er ikke validert")
        self.check_crc_and_validate(img)
        self.set_mode(2)
        self.log(f"Modus etter omstart: {MODE_NAMES.get(self.get_mode(), '?')}")
        return img


# ------------------------------------------------------------------ FPGA
FPGA_CFG = 14 << 16          # FPGAConfigID i originalen
FPGA_DATA = 0x1000 << 16     # FPGAConfigDataID
R_MODE, R_ERASE, R_ERASE_BUSY, R_CRC, R_DONE = 0, 1, 2, 3, 5


class FpgaUpdater(_Base):
    CHUNK = 256
    poll_interval = 1.0
    pause = 0.0

    def _wr(self, addr: int, data: bytes):
        try:
            r = self.link.write(addr, data)
        except ProtocolError as e:
            raise FirmwareError(str(e)) from e
        if len(r) != 8 or r[7] != 1:
            raise FirmwareError(f"skriving til 0x{addr:08X} ble ikke bekreftet")

    def _rd(self, addr: int, n: int) -> bytes:
        try:
            return self.link.read(addr, n)
        except ProtocolError as e:
            raise FirmwareError(str(e)) from e

    def set_mode(self, mode: int):
        self._wr(FPGA_CFG + R_MODE, bytes([mode]))

    def get_mode(self) -> int:
        return self._rd(FPGA_CFG + R_MODE, 1)[0]

    def config_done(self) -> int:
        return self._rd(FPGA_CFG + R_DONE, 1)[0]

    def device_crc(self) -> int:
        return int.from_bytes(self._rd(FPGA_CFG + R_CRC, 2), "little")

    def erase(self, timeout: float = 60.0, poll: Optional[float] = None):
        poll = self.poll_interval if poll is None else poll
        self._wr(FPGA_CFG + R_ERASE, b"\x01")
        self.log("Sletter FPGA-flash …")
        t0 = time.monotonic()
        while True:
            self._check_cancel()
            busy = self._rd(FPGA_CFG + R_ERASE_BUSY, 1)[0]
            elapsed = time.monotonic() - t0
            self.progress(min(int(elapsed), 60), 60, f"Sletter … {int(elapsed)} s")
            if busy != 1:
                self.log(f"Slettet etter {elapsed:.0f} s")
                return
            if elapsed >= timeout:
                raise FirmwareError(f"sletting fortsatt opptatt etter {timeout:.0f} s")
            time.sleep(poll)

    def program(self, img):
        self.log(f"Programmerer {len(img)} byte …")
        for off in range(0, len(img), self.CHUNK):
            self._check_cancel()
            self.progress(off, len(img), "Programmerer")
            try:
                self._wr(FPGA_DATA + off, bytes(img[off:off + self.CHUNK]))
            except FirmwareError as e:
                raise FirmwareError(f"blokk {off // self.CHUNK + 1} ved offset 0x{off:X}: {e}") from e
            if self.pause:
                time.sleep(self.pause)
        self.progress(len(img), len(img), "Programmert")
        self.log("Programmering ferdig")

    # Firmwaren bit-reverserer hver byte (bitSwap) før skriving til FPGA-flashen, men leser tilbake uten å
    # reversere (comm_run.c, FPGA_Config_Data). Tilbakelest data må derfor reverseres før sammenligning.
    _REV = bytes(int(f"{i:08b}"[::-1], 2) for i in range(256))

    def verify(self, img) -> Optional[int]:
        for off in range(0, len(img), self.CHUNK):
            self._check_cancel()
            self.progress(off, len(img), "Verifiserer")
            n = min(self.CHUNK, len(img) - off)
            got = self._rd(FPGA_DATA + off, n).translate(self._REV)
            for i in range(n):
                if got[i] != img[off + i]:
                    self.log(f"Verifisering feilet ved adresse 0x{off + i:X}")
                    return off + i
        self.log("Verifisert uten feil")
        return None

    @staticmethod
    def file_crc(img) -> int:
        return crc16(img, 0, len(img) - 1, 0xFFFF)

    def check_crc(self, img) -> bool:
        dev, want = self.device_crc(), self.file_crc(img)
        self.log(f"CRC fra kortet 0x{dev:04X}, fra filen 0x{want:04X}")
        return dev == want

    def auto(self, img, verify: bool = False):
        """Samme rekkefølge som i originalen, men stopper ved første feil
        (originalen fortsetter og går ut av programmeringsmodus uansett)."""
        self.set_mode(1)
        if self.get_mode() != 1:
            raise FirmwareError("kortet gikk ikke i programmeringsmodus")
        self.erase()
        self.program(img)
        if verify and self.verify(img) is not None:
            raise FirmwareError("verifisering feilet – kortet er fortsatt i programmeringsmodus")
        if not self.check_crc(img):
            raise FirmwareError("CRC stemmer ikke – kortet er fortsatt i programmeringsmodus")
        self.set_mode(0)
        self.log("Programmeringsmodus avsluttet")
