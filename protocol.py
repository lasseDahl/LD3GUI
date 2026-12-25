"""Rammeformat og registertilgang mot KluizDriver-kortet (LPC5526, USB CDC).

Utledet fra KluizPCTool.exe (klassene Barco og SerialPortInterface):

  ramme  = FE <adresse> <nyttelast m/escape> <sjekksum> FF
  escape = byte 0x80, 0xFE eller 0xFF sendes som 0x80, (byte - 0x80)
  sjekk  = (sum(nyttelast) + adresse) & 0xFF   (selve sjekksummen escapes også)
  nyttelast = <cmd> <reg-adresse 4 byte BE> <lengde 2 byte BE> [data ved skriving]
  cmd: 0x89 = les, 0x88 = skriv.  Svaret gjentar hodet (7 byte) etterfulgt av data.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

SOF, EOF, ESC = 0xFE, 0xFF, 0x80
CMD_WRITE, CMD_READ = 0x88, 0x89
HDR_LEN = 7


class ProtocolError(Exception):
    pass


USB_VID, USB_PID = 0x1FC9, 0x0094
USBDEVFS_RESET = 0x5514


def find_usb_node(vid: int = USB_VID, pid: int = USB_PID, sysfs: str = "/sys/bus/usb/devices"):
    """Finner /dev/bus/usb/BBB/DDD for enheten via sysfs (None hvis den ikke finnes)."""
    import os
    try:
        names = os.listdir(sysfs)
    except OSError:
        return None
    for name in names:
        d = os.path.join(sysfs, name)
        try:
            v = int(open(os.path.join(d, "idVendor")).read(), 16)
            p = int(open(os.path.join(d, "idProduct")).read(), 16)
            if (v, p) == (vid, pid):
                bus = int(open(os.path.join(d, "busnum")).read())
                dev = int(open(os.path.join(d, "devnum")).read())
                return f"/dev/bus/usb/{bus:03d}/{dev:03d}"
        except (OSError, ValueError):
            continue
    return None


def _escape(b: int) -> bool:
    return b == ESC or b >= SOF


def encode(payload: bytes, address: int = 0) -> bytes:
    out = bytearray([SOF, address & 0xFF])
    csum = address & 0xFF
    for b in payload:
        if _escape(b):
            out += bytes([ESC, b - ESC])
        else:
            out.append(b)
        csum = (csum + b) & 0xFF
    out += bytes([ESC, csum - ESC]) if _escape(csum) else bytes([csum])
    out.append(EOF)
    return bytes(out)


def decode(frame: bytes) -> tuple[int, bytes]:
    """Returnerer (adresse, nyttelast). Kaster ProtocolError ved feil."""
    try:
        i = frame.index(SOF)
    except ValueError:
        raise ProtocolError("ingen startbyte (FE) i svaret") from None
    out = bytearray()
    while i < len(frame) and frame[i] != EOF:
        if frame[i] == ESC and i + 1 < len(frame):
            out.append((ESC + frame[i + 1]) & 0xFF)
            i += 2
        else:
            out.append(frame[i])
            i += 1
    if i >= len(frame):
        raise ProtocolError("ingen sluttbyte (FF) i svaret")
    if len(out) < 4:
        raise ProtocolError("for kort ramme")
    if sum(out[1:-1]) & 0xFF != out[-1]:
        raise ProtocolError("feil sjekksum i svaret")
    return out[1], bytes(out[2:-1])


class BoardLink:
    """Seriell forbindelse. `log` kalles med (retning, bytes) for TX/RX."""

    def __init__(self, port: str, baud: int = 115200, address: int = 0,
                 timeout: float = 2.0, serial_obj=None,
                 log: Optional[Callable[[str, bytes], None]] = None):
        self.port, self.baud, self.address, self.timeout = port, baud, address, timeout
        self.log = log or (lambda d, b: None)
        self.ser = serial_obj
        self.use_tcflush = False   # True = tcflush (ioctl) før hver kommando; False = les ut som originalen
        self.pace_bytes = 0        # >0: skriv rammen i biter av denne størrelsen ...
        self.pace_delay = 0.002    # ... med denne pausen (sekunder) mellom bitene
        self._owns = serial_obj is None
        self.lock = threading.Lock()

    def open(self):
        if self.ser is None:
            import serial  # pyserial
            self.ser = serial.Serial(self.port, self.baud, bytesize=8, parity="N",
                                     stopbits=1, timeout=0.05, write_timeout=5.0)
            self.ser.dtr = True
            self.ser.rts = True

    def reopen(self, delay: float = 2.0, timeout: float = 20.0):
        """Lukk, vent og åpne igjen (kortet starter på nytt og USB-porten forsvinner en stund)."""
        if not self._owns:     # testmodus med injisert serial-objekt: behold den
            time.sleep(delay)
            return
        self.close()
        time.sleep(delay)
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            for port in self._candidate_ports():
                try:
                    self.port = port
                    self.open()
                    return
                except Exception as e:  # noqa: BLE001
                    last = e
            time.sleep(0.5)
        raise ProtocolError(f"kunne ikke åpne porten igjen: {last}")

    def usb_reset(self, timeout: float = 20.0):
        """USB-reset av enheten (tilsvarer å plugge ut og inn) og åpne porten igjen."""
        import fcntl
        import os
        node = find_usb_node()
        if node is None:
            raise ProtocolError("fant ikke USB-enheten 1fc9:0094 i sysfs")
        try:                       # sjekk tilgang FØR porten lukkes, så en feil ikke etterlater oss frakoblet
            fd = os.open(node, os.O_WRONLY)
        except PermissionError:
            raise ProtocolError(f"ingen tilgang til {node} – installer udev-regelen i README") from None
        except OSError as e:
            raise ProtocolError(f"kunne ikke åpne {node}: {e}") from e
        try:
            self.close()
            fcntl.ioctl(fd, USBDEVFS_RESET)
        except OSError as e:
            raise ProtocolError(f"USB-reset feilet: {e}") from e
        finally:
            os.close(fd)
        self.reopen(delay=1.5, timeout=timeout)

    def _candidate_ports(self):
        ports = [self.port]
        try:
            from serial.tools import list_ports
            ports += [p.device for p in list_ports.comports()
                      if (p.vid, p.pid) == (0x1FC9, 0x0094) and p.device != self.port]
        except Exception:  # noqa: BLE001
            pass
        return ports

    def close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            finally:
                self.ser = None

    # -- lavt nivå -------------------------------------------------------
    def transact(self, payload: bytes) -> bytes:
        with self.lock:
            try:
                return self._transact(payload)
            except ProtocolError:
                raise
            except Exception as e:  # noqa: BLE001
                # Typisk: porten ble lukket/koblet fra under kommunikasjon, eller skrivetidsavbrudd.
                name = type(e).__name__
                if "Timeout" in name:
                    raise ProtocolError("skrivetidsavbrudd: kortet tok ikke imot data") from e
                raise ProtocolError(f"I/O-feil mot porten ({name}: {e}) – "
                                    "ble kortet koblet fra eller porten lukket under kommunikasjon?") from e

    def _transact(self, payload: bytes) -> bytes:
        ser = self.ser
        if ser is None:
            raise ProtocolError("ikke tilkoblet")
        if self.use_tcflush:
            ser.reset_input_buffer()
        else:                      # som originalen: les ut det som ligger der, uten ioctl mot driveren
            n = getattr(ser, "in_waiting", 0)
            if n:
                self.log("RX (gammelt, forkastet)", bytes(ser.read(n)))
        frame = encode(payload, self.address)
        self.log("TX", frame)
        if self.pace_bytes and len(frame) > self.pace_bytes:
            for i in range(0, len(frame), self.pace_bytes):
                ser.write(frame[i:i + self.pace_bytes])
                time.sleep(self.pace_delay)
        else:
            ser.write(frame)
        buf = bytearray()
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            chunk = ser.read(max(1, getattr(ser, "in_waiting", 0) or 1))
            if chunk:
                buf += chunk
                if SOF in buf and EOF in buf[buf.index(SOF):]:
                    break
        else:
            self.log("RX", bytes(buf))
            raise ProtocolError("tidsavbrudd: ingen komplett respons fra kortet")
        self.log("RX", bytes(buf))
        _, resp = decode(bytes(buf))
        return resp

    # -- registre --------------------------------------------------------
    def read(self, addr: int, length: int) -> bytes:
        payload = bytes([CMD_READ]) + addr.to_bytes(4, "big") + length.to_bytes(2, "big")
        resp = self.transact(payload)
        if len(resp) < HDR_LEN or resp[0] != CMD_READ:
            raise ProtocolError(f"uventet svar: {resp[:8].hex(' ')}")
        data = resp[HDR_LEN:]
        if len(data) != length:
            raise ProtocolError(f"ba om {length} byte, fikk {len(data)}")
        return data

    def write(self, addr: int, data: bytes) -> bytes:
        payload = (bytes([CMD_WRITE]) + addr.to_bytes(4, "big")
                   + len(data).to_bytes(2, "big") + bytes(data))
        return self.transact(payload)

    def read_uint(self, addr: int, size: int, signed: bool = False,
                  byteorder: str = "little") -> int:
        return int.from_bytes(self.read(addr, size), byteorder, signed=signed)

    def write_uint(self, addr: int, value: int, size: int,
                   signed: bool = False, byteorder: str = "little") -> bytes:
        return self.write(addr, int(value).to_bytes(size, byteorder, signed=signed))

    # -- kjente oppslag fra originalprogrammet ---------------------------
    def module_pn(self) -> str:
        raw = self.read(0x10004, 16)
        return raw.decode("ascii", "replace").replace("\n", "").replace("\r", "")[:8]

    def identity(self) -> dict:
        """Kortets ID-felt (brukes til å sammenligne med ModuleID i firmware-headeren)."""
        text = lambda b: b.split(b"\x00")[0].decode("ascii", "replace").strip()  # noqa: E731
        return {"article": text(self.read(0x10004, 16)),
                "module_id_number": text(self.read(0x10061, 16)),
                "module_id_byte": self.read(0x7003D, 1)[0]}

    def version_info(self) -> dict:
        """VersionInfo-blokken (70 byte): BOOT- og RUN-versjon pluss byggedato/-tid, slik kortet rapporterer."""
        d = self.read(0, 70)
        txt = lambda b: b.split(b"\x00")[0].decode("ascii", "replace").strip()  # noqa: E731
        return {"boot_version": ".".join(map(str, d[0:3])), "run_version": ".".join(map(str, d[3:6])),
                "boot_date": txt(d[6:22]), "boot_time": txt(d[22:38]),
                "run_date": txt(d[38:54]), "run_time": txt(d[54:70])}

    def versions(self) -> dict:
        boot, run = self.read(0, 3), self.read(3, 3)
        fpga = self.read(0xF0000, 52)
        return {"boot": ".".join(map(str, boot)), "run": ".".join(map(str, run)),
                "fpga": f"{fpga[0]}.{fpga[4]}.{fpga[8]}"}
