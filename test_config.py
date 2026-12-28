"""python -m unittest kluizdriver.test_config -v   (fra mappen over)"""
import json
import struct
import tempfile
import pathlib
import unittest

from . import config as C
from . import protocol as P
from .regmap import RegisterMap
from .test_firmware import SimBoard


def link_for(board):
    link = P.BoardLink("sim", serial_obj=board); link.timeout = 0.05
    return link


def put_ew(board, rm, i, function, enable, le, lw, hw, he):
    base = rm.get("EwConfiguration[0].Function")["a"]
    for k, b in enumerate(struct.pack("<BBhhhh", function, enable, le, lw, hw, he)):
        board.mem[base + 10 * i + k] = b


class T(unittest.TestCase):
    def test_scale_format_parse(self):
        self.assertEqual(C.ew_scale(0x01), (0.01, 2))
        self.assertEqual(C.ew_format(8500, 0x01), "85.00")
        self.assertEqual(C.ew_parse("85.00", 0x01), 8500)
        self.assertEqual(C.ew_parse("12.34", 0x01), 1234)           # ingen flyttallsfeil (1233.99…)
        self.assertEqual(C.ew_parse("85,5", 0x01), 8550)
        self.assertEqual(C.ew_scale(0x62), (0.001, 2))              # type 2, indeks 6
        self.assertEqual(C.ew_scale(0x03), (1.0, 0))                # rå
        self.assertEqual(C.ew_format(-250, 0x05), "-2.50")
        self.assertEqual(C.ew_parse("-1234", 0x03, raw_mode=True), -1234)
        self.assertEqual(C.ew_parse("0x10", 0x03, raw_mode=True), 16)
        with self.assertRaises(ValueError):
            C.ew_parse("400", 0x01)                                  # 40000 > s16
        with self.assertRaises(ValueError):
            C.ew_parse("abc", 0x01)

    def test_units(self):
        self.assertEqual(C.unit_info("Value unit is Ampere x 1000 ([mA])"), ("A", 1000, 3))
        self.assertEqual(C.unit_info("Value is Voltage x 100"), ("V", 100, 2))
        self.assertEqual(C.unit_info("Value unit is Celsius temperatue x 100"), ("°C", 100, 2))
        self.assertEqual(C.unit_info("Value is Voltage x 10000"), ("V", 10000, 4))
        self.assertIsNone(C.unit_info("Value is Volt/ms, the value are converted"))
        self.assertIsNone(C.unit_info("-"))
        self.assertEqual(C.unit_text("Value unit is kiloOhm"), "kΩ")

    def test_entry_bytes_flags_and_order(self):
        e = C.EwEntry(3, "X", "", 0x01, 0x0F, -100, 0, 8000, 9000)
        self.assertEqual(C.EwEntry.from_bytes(3, "X", "", e.to_bytes()), e)
        self.assertEqual(len(e.to_bytes()), 10)
        self.assertEqual(C.flag_text(0), "OK")
        self.assertEqual(C.flag_text(0x08), "HØY FEIL")
        self.assertIn("KORTSLUTNING", C.flag_text(0x40 | 0x04))
        self.assertEqual(C.ew_order_warnings(e), [])
        bad = C.EwEntry(0, "X", "", 1, 0x0F, 0, 500, 100, 900)
        self.assertEqual(len(C.ew_order_warnings(bad)), 1)
        off = C.EwEntry(0, "X", "", 1, 0x00, 5, 4, 3, 2)               # ingen terskler på: ingen advarsel
        self.assertEqual(C.ew_order_warnings(off), [])

    def test_scale_mismatch_warning(self):
        ok = C.EwEntry(0, "T", "Value unit is Celsius temperatue x 100", 0x01, 1, 0, 0, 0, 0)
        self.assertIsNone(ok.scale_mismatch())
        bad = C.EwEntry(0, "T", "Value unit is Celsius temperatue x 100", 0x03, 1, 0, 0, 0, 0)
        self.assertIsNotNone(bad.scale_mismatch())
        unused = C.EwEntry(0, "T", "Value unit is Voltage x 100", 0x00, 0, 0, 0, 0, 0)
        self.assertIsNone(unused.scale_mismatch())


class TEw(unittest.TestCase):
    def setUp(self):
        self.rm = RegisterMap("R7682076")
        self.board = SimBoard()
        for i in range(58):
            put_ew(self.board, self.rm, i, 0x01 if i % 3 else 0x00, 0x0F, -500 - i, -400, 8000, 9000 + i)
        self.cfg = C.EwConfig(link_for(self.board), self.rm)

    def test_layout_and_names(self):
        self.assertEqual(self.cfg.n, 58)
        self.assertEqual(self.cfg.base, 0x50000)
        self.assertEqual(self.cfg.blocks, [(0, 12), (12, 12), (24, 12), (36, 12), (48, 10)])
        self.assertTrue(self.cfg.name(0).startswith("Output1"))
        self.assertEqual(self.cfg.params[0]["a"], 0x40000)

    def test_read_all(self):
        es = self.cfg.read_all()
        self.assertEqual(len(es), 58)
        self.assertEqual(es[5].high_err, 9005)
        self.assertEqual(es[5].function, 0x01)
        self.assertFalse(es[3].used)

    def test_write_changes_touches_only_that_entry(self):
        before = self.cfg.read_all()
        e = before[14]
        e.high_warn, e.enable = 7777, 0x07
        board = self.board
        board.cmds.clear()
        after = self.cfg.write_changes([e])
        self.assertEqual(after[14].high_warn, 7777)
        self.assertEqual(after[14].enable, 0x07)
        for i in (0, 13, 15, 40, 57):
            self.assertEqual(after[i], before[i])
        writes = [c for c in board.cmds if c[0] == 0x88]
        self.assertEqual(len(writes), 1)                                  # én blokk, som originalen
        self.assertEqual(int.from_bytes(writes[0][1:5], "big"), 0x50000 + 120)
        self.assertEqual(int.from_bytes(writes[0][5:7], "big"), 120)

    def test_changes_in_two_blocks_write_two_blocks(self):
        es = self.cfg.read_all()
        es[2].low_err, es[50].high_err = -1, 1
        self.board.cmds.clear()
        self.cfg.write_changes([es[2], es[50]])
        writes = [c for c in self.board.cmds if c[0] == 0x88]
        self.assertEqual([(int.from_bytes(w[1:5], 'big'), int.from_bytes(w[5:7], 'big')) for w in writes],
                         [(0x50000, 120), (0x50000 + 480, 100)])

    def test_rejected_write_raises(self):
        class Rejecting(SimBoard):
            def regs(self, pl):
                r = super().regs(pl)
                return r[:-1] + b"\x00" if pl[0] == 0x88 else r
        b = Rejecting()
        for i in range(58):
            put_ew(b, self.rm, i, 1, 15, 0, 0, 0, 0)
        cfg = C.EwConfig(link_for(b), self.rm)
        e = cfg.read_all()[0]; e.high_err = 5
        with self.assertRaises(C.ConfigError):
            cfg.write_changes([e])

    def test_read_status(self):
        for i in range(58):
            for k, v in enumerate(struct.pack("<h", 100 + i)): self.board.mem[0x40000 + 2 * i + k] = v
        fa = self.rm.get("Internals.ActualEwFlags[0]")["a"]
        self.board.mem[fa + 7] = 0x0C
        live, flags = self.cfg.read_status()
        self.assertEqual(live[3], 103)
        self.assertEqual(flags[7], 0x0C)
        self.assertEqual(len(live), 58)


class TCfg(unittest.TestCase):
    def setUp(self):
        self.rm = RegisterMap("R7682076")
        self.board = SimBoard()
        self.ed = C.ConfigEditor(link_for(self.board), self.rm)

    def f(self, group, label):
        return next(x for x in self.ed.groups[group] if x.label == label)

    def test_groups(self):
        self.assertEqual(list(self.ed.groups), ["Kanal 1", "Kanal 2", "Kanal 3", "Kanal 4", "Generelt"])
        names = {x.label for x in self.ed.groups["Kanal 1"]}
        self.assertTrue({"CurrentLimit", "VoltageLimit", "PowerSupplyModes", "PID_Regulator.P_Factor"} <= names)

    def test_units_limits_and_spare(self):
        cl = self.f("Kanal 1", "CurrentLimit")
        self.assertEqual((cl.unit, cl.divisor, cl.decimals, cl.is_limit), ("A", 1000, 3, True))
        self.assertEqual(cl.to_text(2500), "2.500")
        self.assertEqual(cl.parse("2.5"), 2500)
        self.assertEqual(self.f("Kanal 1", "VoltageLimit").parse("12,5"), 1250)
        self.assertEqual(self.f("Kanal 1", "TemperatureSetpointColdNTC").parse("-5.25"), -525)
        self.assertTrue(self.f("Kanal 1", "DrvChanCfgSpare4").is_spare)
        stv = self.f("Kanal 1", "SelfTestVoltage")                         # beskrivelsen sier Ampere: vises rått
        self.assertEqual(stv.divisor, 1)
        self.assertTrue(stv.note)
        with self.assertRaises(ValueError):
            self.f("Kanal 1", "CurrentLimit").parse("99999999999")

    def test_modes_decode(self):
        self.assertIn("CV", C.decode_modes("PowerSupplyModes", 0))
        self.assertIn("CC", C.decode_modes("PowerSupplyModes", 1))
        self.assertIn("ladestrøm", C.decode_modes("PowerSupplyModes", 0xCC01))
        psm = self.f("Kanal 1", "PowerSupplyModes")
        self.assertEqual(psm.to_text(0xCC01), "0xCC01")
        self.assertEqual(psm.parse("0x0002"), 2)

    def test_write_group_changes_only_changed_register(self):
        cl, vl = self.f("Kanal 2", "CurrentLimit"), self.f("Kanal 2", "VoltageLimit")
        for f_, v in ((cl, 2000), (vl, 1500)):
            for k, b in enumerate(int(v).to_bytes(4, "little", signed=True)): self.board.mem[f_.reg["a"] + k] = b
        other = self.f("Kanal 3", "CurrentLimit")
        for k, b in enumerate((1234).to_bytes(4, "little")): self.board.mem[other.reg["a"] + k] = b
        before = self.ed.read_group("Kanal 2")
        self.board.cmds.clear()
        after = self.ed.write_group("Kanal 2", {cl.path: 3000})
        self.assertEqual(after[cl.path], 3000)
        self.assertEqual(after[vl.path], 1500)
        self.assertEqual({k: v for k, v in after.items() if k not in (cl.path,)},
                         {k: v for k, v in before.items() if k not in (cl.path,)})
        self.assertEqual(self.ed.read_group("Kanal 3")[other.path], 1234)  # annen kanal urørt
        writes = [c for c in self.board.cmds if c[0] == 0x88]
        self.assertEqual(len(writes), 1)                                  # én skriving => én ProcessConfigUpdate

    def test_negative_values(self):
        ts = self.f("Kanal 1", "TemperatureSetpointColdNTC")
        out = self.ed.write_group("Kanal 1", {ts.path: -1234})
        self.assertEqual(out[ts.path], -1234)

    def test_outputs_on(self):
        self.assertFalse(self.ed.outputs_on())
        self.board.mem[self.ed.main_addr] = 3
        self.assertTrue(self.ed.outputs_on())

    def test_other_module_has_several_clusters(self):
        ed = C.ConfigEditor(link_for(SimBoard()), RegisterMap("R7682075"))
        self.assertGreater(len(ed.clusters("Generelt")), 1)
        self.assertIn("SSI_Delay", {x.label for x in ed.groups["Generelt"]})
        sdm = next(x for x in ed.groups["Kanal 1"] if x.label == "SSI_DriverModes")
        self.assertIn("spenningssporing", C.decode_modes(sdm.label, 1))


class TBackup(unittest.TestCase):
    def test_backup_file(self):
        d = pathlib.Path(tempfile.mkdtemp())
        e = C.EwEntry(0, "A", "d", 1, 15, 1, 2, 3, 4)
        p = C.save_backup("ew", C.ew_backup_payload([e]), d)
        self.assertEqual(json.loads(p.read_text())[0]["high_err"], 4)


if __name__ == "__main__":
    unittest.main()
