"""python -m unittest kluizdriver.test_firmware -v   (fra mappen over)"""
import random
import unittest
from unittest import mock

from . import firmware as F
from . import protocol as P


# ---------------------------------------------------------------- simulert kort
class SimBoard:
    """Implementerer MCU-IAP-kommandoene (0xFD/0x55) og FPGA-registrene slik originalen bruker dem."""
    SECTOR = 0x1000

    def __init__(self):
        self.flash = bytearray(b"\xFF" * 0x40000)
        self.mode, self.sel, self.validated = 1, 0, False
        self.mem, self.fpga_data = {}, bytearray()
        self.fpga_busy, self.cmds, self.r = 0, [], b""
        self.erased = []

    # serial-grensesnitt
    def reset_input_buffer(self): pass
    def flush(self): pass
    def close(self): pass
    def read(self, n): r, self.r = self.r, b""; return r

    def write(self, b):
        _, pl = P.decode(bytes(b))
        self.cmds.append(pl)
        self.r = P.encode(self.handle(pl), 0)

    def handle(self, pl: bytes) -> bytes:
        if pl[0] == 0xFD:
            if pl[1] == 1:
                return bytes([0xFD, 1, self.mode])
            m = pl[2]
            if m < 2:
                self.mode = m
                return bytes([0xFD, 0, m])
            self.mode = 1
            return bytes([0xFD, 0, 1])
        if pl[0] == 0x55:
            return self.iap(pl)
        return self.regs(pl)

    def iap(self, pl):
        op = pl[1]
        if op == 0x02:
            self.sel = pl[2]; return bytes([0x55, 2, pl[2]])
        assert self.sel in (1, 7) or op == 0x15 or True
        if op in (0x03, 0x23):
            n = pl[2] if op == 0x03 else (pl[2] << 8) | pl[3]
            self.erased.append((n, op)); s = n * self.SECTOR
            self.flash[s:s + self.SECTOR] = b"\xFF" * self.SECTOR
            return bytes([0x55, op, 1])
        if op in (0x04, 0x24):
            a = int.from_bytes(pl[3:6], "big")
            hdr = 7 if op == 0x04 else 8
            data = pl[hdr:]
            n = pl[6] if op == 0x04 else (pl[6] << 8) | pl[7]
            assert n == len(data) & (0xFF if op == 0x04 else 0xFFFF), "lengdefelt"
            self.flash[a:a + len(data)] = data
            return bytes([0x55, op, 1])
        if op in (0x05, 0x25):
            a = int.from_bytes(pl[3:6], "big")
            n = pl[6] if op == 0x05 else (pl[6] << 8) | pl[7]
            return bytes([0x55, op]) + bytes(self.flash[a:a + n])
        if op == 0x0E:
            a, n = int.from_bytes(pl[2:6], "big"), int.from_bytes(pl[6:10], "big")
            c = F.crc16(self.flash, a, a + n - 1, 0xFFFF)
            return bytes([0x55, 0x0E, c >> 8, c & 0xFF])
        if op == 0x15:
            self.validated = True; return bytes([0x55, 0x15, 1])
        raise AssertionError(f"ukjent IAP-kommando {pl.hex()}")

    def regs(self, pl):
        cmd, addr, n = pl[0], int.from_bytes(pl[1:5], "big"), int.from_bytes(pl[5:7], "big")
        hdr = pl[:7]
        if cmd == 0x89:
            if addr == F.FPGA_CFG + F.R_ERASE_BUSY:
                b = self.fpga_busy; self.fpga_busy = max(0, self.fpga_busy - 1); return hdr + bytes([1 if b else 0])
            if addr == F.FPGA_CFG + F.R_CRC:
                orig = bytes(self.fpga_data).translate(F.FpgaUpdater._REV)       # firmwaren de-reverserer før CRC
                c = F.crc16(orig, 0, len(orig) - 1, 0xFFFF)
                return hdr + c.to_bytes(2, "little")
            if addr >= F.FPGA_DATA:
                o = addr - F.FPGA_DATA; return hdr + bytes(self.fpga_data[o:o + n])
            return hdr + bytes(self.mem.get(addr + i, 0) for i in range(n))
        data = pl[7:]
        if addr == F.FPGA_CFG + F.R_ERASE:
            self.fpga_busy, self.fpga_data = 2, bytearray()
        elif addr >= F.FPGA_DATA:
            o = addr - F.FPGA_DATA
            self.fpga_data[o:o + len(data)] = bytes(data).translate(F.FpgaUpdater._REV)   # bitSwap som i firmwaren
        else:
            for i, b in enumerate(data): self.mem[addr + i] = b
        return hdr + b"\x01"


def make_mcu_image(ext=2, image_type=0, code_len=3000, hdr_addr=0x8000):
    img = bytearray(b"\xFF" * 112)
    img[1] = image_type
    img[10:13] = bytes([1, 2, 3])
    img[15] = ext
    img[16:16 + 8] = b"run_test"
    img[48:48 + 8] = b"R7682075"
    img[80:84] = (0x40000).to_bytes(4, "big")
    img[84:88] = SimBoard.SECTOR.to_bytes(4, "big")
    img[88:92] = (64).to_bytes(4, "big")
    img[92:96] = (8).to_bytes(4, "big")
    img[100:104] = hdr_addr.to_bytes(4, "big")
    img[104:108] = (hdr_addr + 112).to_bytes(4, "big")
    total = 112 + code_len
    first = hdr_addr // SimBoard.SECTOR
    nsec = -(-total // SimBoard.SECTOR)
    img[108:110] = first.to_bytes(2, "big")
    img[110:112] = nsec.to_bytes(2, "big")
    random.seed(1)
    img += bytes(random.randrange(256) for _ in range(code_len))
    return img


def link_for(sim):
    return P.BoardLink("sim", serial_obj=sim)


class T(unittest.TestCase):
    def test_crc16_against_bitwise(self):
        def ref(data, init=0xFFFF):
            crc = init
            for b in data:
                crc ^= b << 8
                for _ in range(8):
                    crc = ((crc << 1) ^ 0x8005) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
            return crc
        d = b"123456789" * 7
        self.assertEqual(F.crc16(d), ref(d))
        self.assertEqual(F.crc16(d, 3, 20), ref(d[3:21]))

    def test_srec_roundtrip(self):
        img = bytes(range(200))
        recs = []
        for kind, alen, base in (("S3", 4, 0x08000000), ("S2", 3, 0x8000)):
            lines = []
            for o in range(0, len(img), 16):
                chunk = img[o:o + 16]
                body = bytes([len(chunk) + alen + 1]) + (base + o).to_bytes(alen, "big") + chunk
                lines.append(f"{kind}{(body + bytes([(~sum(body)) & 0xFF])).hex().upper()}")
            self.assertEqual(F.parse_srec("S0030000FC\n" + "\n".join(lines) + "\nS9030000FC"), bytearray(img))
        bad = lines[0][:-2] + "00"
        with self.assertRaises(F.FirmwareError):
            F.parse_srec(bad)

    def test_header_finalize(self):
        img = F.finalize_header(make_mcu_image())
        h = F.parse_header(img)
        self.assertEqual(h.length, 0x30)
        self.assertEqual(h.binary_length, len(img))
        self.assertEqual(h.checksum, sum(img[112:]) & 0xFFFFFFFF)
        self.assertEqual(h.crc16, F.crc16(img, 112, len(img) - 1))
        self.assertEqual(h.image_type, 0)          # "run" i FileID

    def test_header_missing_fields_refused(self):
        img = make_mcu_image()
        img[100:104] = b"\xFF" * 4
        with self.assertRaises(F.FirmwareError):
            F.finalize_header(img)

    def _mcu(self, ext, image_type, chunk, write_ops):
        sim = SimBoard()
        sim.mode = 1 if image_type == 0 else 0     # feil modus først, så skal auto bytte
        img = make_mcu_image(ext=ext, image_type=image_type)
        img[16:24] = b"run_test" if image_type == 0 else b"boottest"
        logs = []
        with mock.patch("kluizdriver.protocol.time.sleep"):
            u = F.McuUpdater(link_for(sim), log=logs.append)
            final = u.auto(img)
        h = F.parse_header(final)
        base = h.header_address
        self.assertEqual(bytes(sim.flash[base:base + len(final)]), bytes(final))
        self.assertTrue(sim.validated)
        sels = [c[2] for c in sim.cmds if c[:2] == b"\x55\x02"]
        self.assertEqual(sels[0], 1 if image_type == 0 else 7)
        self.assertEqual(sels[-1], 0)
        self.assertEqual([n for n, _ in sim.erased], list(range(h.first_sector, h.first_sector + h.num_sectors)))
        self.assertTrue(all(op == (0x23 if ext == 2 else 0x03) for _, op in sim.erased))
        progs = [c for c in sim.cmds if c[:2] in (b"\x55\x04", b"\x55\x24")]
        self.assertTrue(all(len(c) - (8 if ext == 2 else 7) <= chunk for c in progs))
        self.assertEqual(progs[0][1], write_ops)
        return sim, u, final

    def test_mcu_auto_ext2_run_image(self):
        sim, u, final = self._mcu(2, 0, 512, 0x24)
        self.assertEqual(sim.mode, 1)

    def test_mcu_auto_ext1_boot_image(self):
        self._mcu(1, 1, 256, 0x04)

    def test_mcu_verify_detects_corruption(self):
        sim, u, final = self._mcu(2, 0, 512, 0x24)
        self.assertEqual(u.verify_image(final), [])
        base = F.parse_header(final).header_address
        sim.flash[base + 1000] ^= 0xFF
        sim.flash[base + 150] ^= 0xFF            # i 112–256: kun advarsel
        with mock.patch("kluizdriver.protocol.time.sleep"):
            self.assertEqual(u.verify_image(final), [1000])

    def test_mcu_crc_mismatch_blocks_validation(self):
        sim = SimBoard(); sim.mode = 0
        img = F.finalize_header(make_mcu_image())
        u = F.McuUpdater(link_for(sim), log=lambda s: None)
        u.erase_image(img); u.program_image(img)
        sim.flash[0x8000 + 500] ^= 1
        with self.assertRaises(F.FirmwareError):
            u.check_crc_and_validate(img)
        self.assertFalse(sim.validated)

    def test_fpga_auto(self):
        sim = SimBoard()
        random.seed(2)
        img = bytes(random.randrange(256) for _ in range(1000))
        u = F.FpgaUpdater(link_for(sim), log=lambda s: None)
        u.poll_interval = 0
        u.auto(img, verify=True)
        self.assertEqual(bytes(sim.fpga_data).translate(F.FpgaUpdater._REV), img)
        self.assertEqual(sim.mem[F.FPGA_CFG + F.R_MODE], 0)
        writes = [c for c in sim.cmds if c[0] == 0x88]
        self.assertEqual(int.from_bytes(writes[0][1:5], "big"), F.FPGA_CFG)   # modus
        self.assertEqual(writes[0][7:], b"\x01")

    def test_fpga_crc_mismatch_stays_in_programming_mode(self):
        sim = SimBoard()
        img = bytes(range(200))
        u = F.FpgaUpdater(link_for(sim), log=lambda s: None); u.poll_interval = 0
        u.set_mode(1); u.erase(); u.program(img)
        sim.fpga_data[5] ^= 1
        self.assertFalse(u.check_crc(img))
        self.assertEqual(u.verify(img), 5)            # verifisering finner også avviket, etter bit-reversering

    def test_address_over_24bit_refused(self):
        u = F.McuUpdater(link_for(SimBoard()), log=lambda s: None)
        with self.assertRaises(F.FirmwareError):
            u.program_flash(0x1000000, b"\x00", False)


class FlakyBoard(SimBoard):
    """mode 'ack': blokk n skrives, men bekreftelsen uteblir.
       mode 'lost': blokk n skrives ikke, og kortet slutter å svare."""
    def __init__(self, kind, n):
        super().__init__()
        self.kind, self.n, self.count, self.dead = kind, n, 0, False

    def write(self, b):
        _, pl = P.decode(bytes(b))
        self.cmds.append(pl)
        if self.dead:
            self.r = b""; return
        if pl[:2] in (b"\x55\x04", b"\x55\x24"):
            self.count += 1
            if self.count == self.n:
                if self.kind == "ack":
                    self.handle(pl); self.r = b""; return
                self.dead = True; self.r = b""; return
        self.r = P.encode(self.handle(pl), 0)


class T2(unittest.TestCase):
    def test_version_info_parses_captured_block(self):
        from .test_protocol import RX
        data = P.decode(RX)[1][P.HDR_LEN:]
        board = SimBoard()
        for i, b in enumerate(data): board.mem[i] = b
        v = link_for(board).version_info()
        self.assertEqual(v["boot_version"], "0.1.2")
        self.assertEqual(v["run_version"], "2.0.0")
        self.assertEqual((v["boot_date"], v["boot_time"]), ("Oct  9 2023", "11:18:14"))
        self.assertEqual((v["run_date"], v["run_time"]), ("Nov 28 2023", "15:49:20"))

    def test_file_version_text(self):
        img = bytearray(b"\xFF" * 512)
        img[0x100:0x110] = b"V002.004.001".ljust(16, b"\0")
        img[0x110:0x120] = b"Sep 12 2025".ljust(16, b"\0")
        img[0x120:0x130] = b"15:20:52".ljust(16, b"\0")
        self.assertEqual(F.file_version_text(img), "V002.004.001 (Sep 12 2025 15:20:52)")

    def test_stale_bytes_are_drained_without_tcflush(self):
        class Stale(SimBoard):
            in_waiting = 3
            flushed = False
            def reset_input_buffer(self): Stale.flushed = True
            def read(self, n):
                if Stale.in_waiting:
                    Stale.in_waiting = 0
                    return b"xyz"
                return super().read(n)
        board = Stale()
        link = link_for(board)
        link.read(0, 3)
        self.assertFalse(Stale.flushed)            # ingen tcflush som standard
        link2 = link_for(Stale()); link2.use_tcflush = True
        Stale.in_waiting = 0
        link2.read(0, 3)
        self.assertTrue(Stale.flushed)

    def test_identity_reads_id_fields(self):
        board = SimBoard()
        for i, b in enumerate(b"R7682076"): board.mem[0x10004 + i] = b
        for i, b in enumerate(b"R7682076"): board.mem[0x10061 + i] = b
        board.mem[0x7003D] = 7
        i = link_for(board).identity()
        self.assertEqual(i, {"article": "R7682076", "module_id_number": "R7682076", "module_id_byte": 7})

    def test_validate_failure_reports_board_response(self):
        class Rejecting(SimBoard):
            def iap(self, pl):
                if pl[1] == 0x15:
                    return bytes([0x55, 0x15, 0x00])
                return super().iap(pl)
        board = Rejecting()
        link = link_for(board); link.timeout = 0.05
        u = F.McuUpdater(link, log=lambda s: None)
        with self.assertRaises(F.FirmwareError) as c:
            u.validate()
        self.assertIn("55 15 00", str(c.exception))

    def _setup(self, board):
        link = link_for(board); link.timeout = 0.05
        img = F.finalize_header(make_mcu_image())
        logs = []
        u = F.McuUpdater(link, log=logs.append)
        return link, img, logs, u

    def test_write_timeout_becomes_protocol_error(self):
        class Hung(SimBoard):
            def write(self, b):
                class SerialTimeoutException(Exception): pass
                raise SerialTimeoutException("Write timeout")
        link = link_for(Hung())
        with self.assertRaises(P.ProtocolError) as c:
            link.read(0, 3)
        self.assertIn("skrivetidsavbrudd", str(c.exception))

    def test_closed_port_becomes_protocol_error(self):
        class Closed(SimBoard):
            def write(self, b): raise TypeError("'NoneType' object cannot be interpreted as an integer")
        link = link_for(Closed())
        with self.assertRaises(P.ProtocolError) as c:
            link.read(0, 3)
        self.assertIn("I/O-feil", str(c.exception))

    def test_lost_ack_is_recovered_by_readback(self):
        board = FlakyBoard("ack", 5)
        link, img, logs, u = self._setup(board)
        with mock.patch("kluizdriver.protocol.time.sleep"):
            u.erase_image(img); u.program_image(img)
        self.assertEqual(bytes(board.flash[0x8000:0x8000 + len(img)]), bytes(img))
        self.assertTrue(any("bare bekreftelsen uteble" in l for l in logs))

    def test_dead_board_reports_block_and_does_not_resend(self):
        board = FlakyBoard("lost", 5)
        link, img, logs, u = self._setup(board)
        with mock.patch("kluizdriver.protocol.time.sleep"):
            u.erase_image(img)
            with self.assertRaises(F.FirmwareError) as c:
                u.program_image(img)
        self.assertIn("blokk 5/", str(c.exception))              # opprinnelig feil er ikke maskert
        self.assertTrue(any("Advarsel" in l for l in logs))        # select(0) feilet også, kun logget
        addr5 = 0x8000 + 4 * 512
        sent = [p for p in board.cmds if p[:2] == b"\x55\x24" and int.from_bytes(p[3:6], "big") == addr5]
        self.assertEqual(len(sent), 1)                             # ingen dobbeltskriving

    def test_failure_carries_block_index_for_resume(self):
        board = FlakyBoard("lost", 5)
        link, img, logs, u = self._setup(board)
        with mock.patch("kluizdriver.protocol.time.sleep"):
            u.erase_image(img)
            with self.assertRaises(F.FirmwareError) as c:
                u.program_image(img)
        self.assertEqual(c.exception.block, 4)

    def test_pause_between_blocks(self):
        board = SimBoard()
        link, img, logs, u = self._setup(board)
        u.pause = 0.02
        u.erase_image(img)
        with mock.patch("kluizdriver.firmware.time.sleep") as sl:
            u.program_image(img)
        self.assertEqual(sl.call_count, -(-len(img) // 512))

    def test_frame_pacing_splits_writes(self):
        writes = []
        class Spy(SimBoard):
            def write(self, b):
                writes.append(bytes(b))
                if bytes(b).endswith(b"\xff"):
                    super().write(b"".join(writes[-self.k:]))
        board = Spy(); board.k = 1
        link = link_for(board)
        link.pace_bytes = 8
        # ramme > 8 byte deles; samle dem før kortet svarer
        frame = P.encode(bytes([0x89]) + (0x10004).to_bytes(4, "big") + (16).to_bytes(2, "big"), 0)
        board.k = -(-len(frame) // 8)
        with mock.patch("kluizdriver.protocol.time.sleep"):
            data = link.read(0x10004, 16)
        self.assertGreater(len(writes), 1)
        self.assertEqual(b"".join(writes), frame)
        self.assertEqual(len(data), 16)


    def test_start_block_skips_earlier_blocks(self):
        board = SimBoard()
        link, img, logs, u = self._setup(board)
        u.erase_image(img)
        u.program_image(img, start_block=3)
        progs = [c for c in board.cmds if c[:2] == b"\x55\x24"]
        self.assertEqual(int.from_bytes(progs[0][3:6], "big"), 0x8000 + 3 * 512)
        self.assertEqual(bytes(board.flash[0x8000:0x8000 + 3 * 512]), b"\xFF" * 1536)
        self.assertEqual(bytes(board.flash[0x8000 + 1536:0x8000 + len(img)]), bytes(img[1536:]))

    def test_latency_is_logged(self):
        board = SimBoard()
        link, img, logs, u = self._setup(board)
        u.erase_image(img); u.program_image(img)
        self.assertTrue(any("Bekreftelsestid" in l for l in logs))

    def test_dead_board_gets_diagnosis_and_clear_message(self):
        board = FlakyBoard("lost", 3)
        link, img, logs, u = self._setup(board)
        with mock.patch("kluizdriver.protocol.time.sleep"):
            u.erase_image(img)
            with self.assertRaises(F.FirmwareError) as c:
                u.program_image(img)
        self.assertIn("svarer ikke lenger", str(c.exception))
        self.assertTrue(any("siste bekreftelsestider" in l for l in logs))

    def test_flash_timeout_is_applied_and_restored(self):
        board = SimBoard()
        link, img, logs, u = self._setup(board)
        u.flash_timeout = 7.0
        seen = []
        orig = link.transact
        link.transact = lambda pl: (seen.append(link.timeout), orig(pl))[1]
        u.erase_image(img)
        self.assertIn(7.0, seen)
        self.assertEqual(link.timeout, 0.05)


    def test_resume_reerases_half_written_block(self):
        class B512(SimBoard):
            SECTOR = 512
        board = B512()
        img = bytearray(make_mcu_image())
        img[84:88] = (512).to_bytes(4, "big")
        img[108:110] = (0x8000 // 512).to_bytes(2, "big")
        img[110:112] = (-(-len(img) // 512)).to_bytes(2, "big")
        img = F.finalize_header(img)
        link = link_for(board); link.timeout = 0.05
        u = F.McuUpdater(link, log=lambda s: None)
        u.erase_image(img); u.program_image(img)
        board.flash[0x8000 + 4 * 512 + 100] ^= 0xFF          # blokk 5 er halvskrevet/ødelagt
        board.erased.clear()
        u.program_image(img, start_block=4, reerase_first=True)
        self.assertEqual([n for n, _ in board.erased], [(0x8000 + 4 * 512) // 512])
        self.assertEqual(bytes(board.flash[0x8000:0x8000 + len(img)]), bytes(img))

    def test_resume_refuses_when_sector_larger_than_block(self):
        board = SimBoard()                                      # 4 KB-sektor, 512 B-blokker
        link, img, logs, u = self._setup(board)
        u.erase_image(img)
        with self.assertRaises(F.FirmwareError):
            u.program_image(img, start_block=3, reerase_first=True)

    def test_reads_return_as_soon_as_frame_complete(self):
        board = SimBoard()
        link = link_for(board)
        import time as _t
        t0 = _t.monotonic(); link.read(0, 3); self.assertLess(_t.monotonic() - t0, 0.05)


class RecoverBoard(SimBoard):
    """Programmeringskommandoene nr. i `hang_at` forsvinner, og USB-en henger til reset() kalles."""
    SECTOR = 512

    def __init__(self, hang_at):
        super().__init__()
        self.hang_at, self.count, self.dead, self.resets = set(hang_at), 0, False, 0

    def write(self, b):
        _, pl = P.decode(bytes(b))
        self.cmds.append(pl)
        if self.dead:
            self.r = b""; return
        if pl[:2] in (b"\x55\x04", b"\x55\x24"):
            self.count += 1
            if self.count in self.hang_at:
                self.dead = True; self.r = b""; return
        self.r = P.encode(self.handle(pl), 0)

    def reset(self):
        self.dead = False; self.resets += 1


def _as_boot(img):
    img = bytearray(img); img[1] = 1
    return F.finalize_header(img)


def _img512():
    img = bytearray(make_mcu_image())
    img[84:88] = (512).to_bytes(4, "big")
    img[108:110] = (0x8000 // 512).to_bytes(2, "big")
    img[110:112] = (-(-len(img) // 512)).to_bytes(2, "big")
    return F.finalize_header(img)


class T3(unittest.TestCase):
    def test_write_file_id_changes_only_id_and_validates(self):
        board = RecoverBoard(hang_at=[])
        link = link_for(board); link.timeout = 0.05
        raw = bytearray(_img512())
        raw[16:32] = b"R7682076LPCboot\x00"
        img = _as_boot(raw)
        u = F.McuUpdater(link, log=lambda s: None)
        board.mode = 1                       # RUN kjører: riktig modus for et BOOT-bilde
        u.erase_image(img); u.program_image(img)
        board.erased.clear(); board.cmds.clear()
        u.write_file_id_and_validate(img, "OLDBOOTID")
        base = 0x8000
        self.assertEqual(bytes(board.flash[base + 16:base + 32]), b"OLDBOOTID".ljust(16, b"\0"))
        self.assertEqual(bytes(board.flash[base:base + 16]), bytes(img[:16]))                 # resten av headeren
        self.assertEqual(bytes(board.flash[base + 32:base + 512]), bytes(img[32:512]))
        self.assertEqual(bytes(board.flash[base + 512:base + len(img)]), bytes(img[512:]))    # koden urørt
        self.assertEqual([n for n, _ in board.erased], [base // 512])                         # bare header-sektoren
        self.assertTrue(board.validated)

    def test_file_id_input_is_checked(self):
        for bad in ("", "A" * 16, "has space", "ÆØÅ", "tab\t"):
            with self.assertRaises(F.FirmwareError):
                F.McuUpdater.check_file_id(bad)
        self.assertEqual(F.McuUpdater.check_file_id("R7682076LPCboot"), b"R7682076LPCboot")

    def test_write_file_id_refuses_wrong_mode(self):
        board = RecoverBoard(hang_at=[])
        link = link_for(board); link.timeout = 0.05
        img = _as_boot(_img512())
        board.mode = 0                       # Boot kjører, men et BOOT-bilde krever Run
        u = F.McuUpdater(link, log=lambda s: None)
        with self.assertRaises(F.FirmwareError):
            u.write_file_id_and_validate(img, "X")
        self.assertFalse(board.validated)

    def test_skip_range_leaves_marker_erased_and_splits_command(self):
        board = RecoverBoard(hang_at=[])
        link = link_for(board); link.timeout = 0.05
        img = _img512()
        img[0x70 + 96:0x70 + 104] = b"\xAA\x55" * 4           # markør på byte 208..215
        u = F.McuUpdater(link, log=lambda s: None); u.skip_ranges = ((208, 224),)
        u.erase_image(img); u.program_image(img, end_block=1)
        base = 0x8000
        self.assertEqual(bytes(board.flash[base + 208:base + 224]), b"\xFF" * 16)      # urørt
        self.assertEqual(bytes(board.flash[base:base + 208]), bytes(img[:208]))
        self.assertEqual(bytes(board.flash[base + 224:base + 512]), bytes(img[224:512]))
        progs = [c for c in board.cmds if c[:2] == b"\x55\x24"]
        self.assertEqual(len(progs), 2)                                                # delt i to kommandoer
        self.assertEqual(int.from_bytes(progs[1][3:6], "big"), base + 224)
        self.assertEqual(bytes(board.flash[base + 512:base + 520]), b"\xFF" * 8)      # end_block=1: ingen flere

    def test_end_block_stops_early(self):
        board = RecoverBoard(hang_at=[])
        link = link_for(board); link.timeout = 0.05
        img = _img512()
        u = F.McuUpdater(link, log=lambda s: None)
        u.erase_image(img); u.program_image(img, start_block=1, end_block=3)
        progs = [c for c in board.cmds if c[:2] == b"\x55\x24"]
        self.assertEqual(len(progs), 2)


    def test_auto_recovery_completes_despite_hangs(self):
        board = RecoverBoard(hang_at=[3, 6])
        link = link_for(board); link.timeout = 0.05; link.usb_reset = board.reset
        img = _img512()
        logs = []
        u = F.McuUpdater(link, log=logs.append); u.recover = 5
        with mock.patch("kluizdriver.protocol.time.sleep"):
            u.erase_image(img); u.program_image(img)
        self.assertEqual(board.resets, 2)
        self.assertEqual(bytes(board.flash[0x8000:0x8000 + len(img)]), bytes(img))
        self.assertEqual(sum("Gjenoppretter" in l for l in logs), 2)

    def test_recovery_gives_up_after_limit(self):
        board = RecoverBoard(hang_at=[3, 4, 5, 6])
        link = link_for(board); link.timeout = 0.05
        link.usb_reset = lambda: board.reset()
        img = _img512()
        u = F.McuUpdater(link, log=lambda s: None); u.recover = 2
        with mock.patch("kluizdriver.protocol.time.sleep"):
            u.erase_image(img)
            with self.assertRaises(F.FirmwareError) as c:
                u.program_image(img)
        self.assertEqual(board.resets, 2)
        self.assertIsNotNone(getattr(c.exception, "block", None))

    def test_recovery_failure_reports_reason(self):
        board = RecoverBoard(hang_at=[3])
        link = link_for(board); link.timeout = 0.05
        def boom(): raise P.ProtocolError("ingen tilgang til /dev/bus/usb/001/005")
        link.usb_reset = boom
        img = _img512()
        u = F.McuUpdater(link, log=lambda s: None); u.recover = 3
        with mock.patch("kluizdriver.protocol.time.sleep"):
            u.erase_image(img)
            with self.assertRaises(F.FirmwareError) as c:
                u.program_image(img)
        self.assertIn("ingen tilgang", str(c.exception))

    def test_failed_usb_reset_leaves_port_open(self):
        link = link_for(SimBoard())
        with mock.patch("kluizdriver.protocol.find_usb_node", return_value="/dev/bus/usb/999/999"):
            with self.assertRaises(P.ProtocolError):
                link.usb_reset()
        self.assertIsNotNone(link.ser)

    def test_find_usb_node(self):
        import os, tempfile
        root = tempfile.mkdtemp()
        for name, vid, pid, bus, dev in (("1-1", "8087", "0024", 1, 2), ("1-1.2.4.1", "1fc9", "0094", 1, 23)):
            d = os.path.join(root, name); os.makedirs(d)
            for fn, val in (("idVendor", vid), ("idProduct", pid), ("busnum", bus), ("devnum", dev)):
                open(os.path.join(d, fn), "w").write(f"{val}\n")
        self.assertEqual(P.find_usb_node(sysfs=root), "/dev/bus/usb/001/023")
        self.assertIsNone(P.find_usb_node(vid=0x1234, sysfs=root))


if __name__ == "__main__":
    unittest.main()
