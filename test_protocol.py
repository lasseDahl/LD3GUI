"""Kjør:  python -m unittest kluizdriver.test_protocol -v   (fra mappen over)"""
import re
import unittest

from . import protocol as P
from . import regmap as R


def c_bytes(s: str) -> bytes:
    """Tolker strace-notasjon (\\376\\0\\211 osv.) til bytes."""
    out, i = bytearray(), 0
    while i < len(s):
        if s[i] == "\\":
            m = re.match(r"\\([0-7]{1,3})", s[i:])
            out.append(int(m.group(1), 8))
            i += len(m.group(0))
        else:
            out.append(ord(s[i]))
            i += 1
    return bytes(out)


# Fra strace av KluizPCTool.exe mot ekte kort (versjonsspørring, 70 byte fra adresse 0)
TX = c_bytes(r"\376\0\211\0\0\0\0\0F\317\377")
RX = c_bytes(r"\376\0\211\0\0\0\0\0F\0\1\2\2\0\0Oct  9 2023\0\0\0\0\00011:18:14"
             r"\0\0\0\0\0\0\0\0Nov 28 2023\0\0\0\0\00015:49:20\0\0\0\0\0\0\0\0K\377")


class FakeSerial:
    def __init__(self, replies):
        self.replies, self.sent = list(replies), []
    def reset_input_buffer(self): pass
    def flush(self): pass
    def write(self, b): self.sent.append(bytes(b)); self._r = self.replies.pop(0)
    def read(self, n): r, self._r = self._r, b""; return r
    def close(self): pass


class T(unittest.TestCase):
    def test_encode_matches_captured_request(self):
        payload = bytes([P.CMD_READ]) + (0).to_bytes(4, "big") + (70).to_bytes(2, "big")
        self.assertEqual(P.encode(payload, 0), TX)

    def test_decode_captured_response(self):
        self.assertEqual(len(RX), 81)
        addr, pl = P.decode(RX)
        self.assertEqual(addr, 0)
        self.assertEqual(pl[0], P.CMD_READ)
        data = pl[P.HDR_LEN:]
        self.assertEqual(len(data), 70)
        self.assertEqual(data[:3], bytes([0, 1, 2]))
        self.assertIn(b"Oct  9 2023", data)
        self.assertIn(b"Nov 28 2023", data)

    def test_escape_roundtrip(self):
        for payload in (bytes([0x80, 0xFE, 0xFF, 1, 2]), bytes(range(256)), b"\x00" * 5):
            for addr in (0, 1, 0x7F):
                a, back = P.decode(P.encode(payload, addr))
                self.assertEqual((a, back), (addr, payload))

    def test_bad_checksum(self):
        bad = bytearray(RX); bad[20] ^= 1
        with self.assertRaises(P.ProtocolError):
            P.decode(bytes(bad))

    def test_link_read(self):
        link = P.BoardLink("fake", serial_obj=FakeSerial([RX]))
        data = link.read(0, 70)
        self.assertEqual(link.ser.sent[0], TX)
        self.assertEqual(data[:3], b"\x00\x01\x02")

    def test_regmap(self):
        for m in R.MODULES:
            rm = R.RegisterMap(m)
            self.assertIsNotNone(rm.get("Control_Request.MainOnOff"))
            self.assertEqual(rm.get("Control_Request.MainOnOff")["a"], 589824)
            self.assertEqual(rm.get("Parameters.P12VInputVoltage")["a"], 262240)
        r = R.Reg(p="x", a=0, sb=2, bc=3, rw="RW", t="u8", s=None, d="", nv=None)
        self.assertEqual(R.encode_value(r, 5, b"\xff"), bytes([(0xFF & ~0x1C) | (5 << 2)]))
        self.assertEqual(R.decode_value(r, bytes([5 << 2])), 5)


if __name__ == "__main__":
    unittest.main()
