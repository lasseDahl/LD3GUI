"""KluizDriver – Python-erstatning for fanen «KluizDriver» i KluizPCTool.

Start:  python -m kluizdriver        (krever: pip install pyserial; Linux: tkinter)
"""
from __future__ import annotations

import queue
import subprocess
import threading
import traceback
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import firmware as F
from .config_tab import ConfigTab

from .protocol import BoardLink, ProtocolError
from .regmap import (MODULES, RegisterMap, decode_value, encode_value, scale_for)

CHANNELS = 4
MM_WARN = ("ModemManager kjører. Den sender AT-kommandoer til nye USB-serieporter, og slike byte midt i en "
           "oppdatering kan forvirre kortet. Stopp den og koble kortet fra og til:\n\n"
           "  sudo systemctl stop ModemManager\n\n(Permanent: lag /etc/udev/rules.d/99-kluiz.rules med\n"
           "  ATTRS{idVendor}==\"1fc9\", ATTRS{idProduct}==\"0094\", ENV{ID_MM_DEVICE_IGNORE}=\"1\"\n"
           "og kjør «sudo udevadm control --reload»).")


def modemmanager_active() -> bool:
    try:
        r = subprocess.run(["systemctl", "is-active", "ModemManager"], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() == "active"
    except Exception:  # noqa: BLE001
        return False


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("KluizDriver")
        self.geometry("980x700")
        self.link: BoardLink | None = None
        self.regmap: RegisterMap | None = None
        self.q: queue.Queue = queue.Queue()
        self.busy = threading.Lock()
        self.auto = tk.BooleanVar(value=False)
        self.risk = tk.BooleanVar(value=False)
        self.cancel_flag = threading.Event()
        self.mcu_img = None
        self.mcu_hdr = None
        self.fpga_img = None
        self._opt_pause = 0.0
        self._opt_recover = 0
        self._opt_skip = ()
        self._build()
        self.after(50, self._pump)

    # ---------------- bakgrunnsjobber (hold GUI responsivt) ----------------
    def run(self, fn, done=None):
        def work():
            try:
                with self.busy:
                    res = fn()
                self.q.put((done, res, None))
            except Exception as e:  # noqa: BLE001
                self.q.put((done, None, e))
        threading.Thread(target=work, daemon=True).start()

    def _pump(self):
        try:
            while True:
                done, res, err = self.q.get_nowait()
                if err is not None:
                    self.status(f"Feil: {err}")
                    self.logline(f"FEIL: {err}")
                elif done:
                    done(res)
        except queue.Empty:
            pass
        self.after(50, self._pump)

    def status(self, text):
        self.sb.config(text=text)

    def logline(self, text):
        self.log.insert("end", text + "\n")
        self.log.see("end")

    def need_link(self) -> bool:
        if not self.link:
            messagebox.showinfo("Ikke tilkoblet", "Koble til kortet først.")
            return False
        return True

    # ---------------- GUI ----------------
    def _build(self):
        top = ttk.Frame(self, padding=6)
        top.pack(fill="x")
        ttk.Label(top, text="Port:").pack(side="left")
        self.port = ttk.Combobox(top, width=18, values=self._ports())
        self.port.pack(side="left", padx=4)
        if self.port["values"]:
            self.port.set(self.port["values"][0])
        ttk.Button(top, text="↻", width=3, command=lambda: self.port.config(values=self._ports())).pack(side="left")
        ttk.Label(top, text="Baud:").pack(side="left", padx=(10, 0))
        self.baud = ttk.Entry(top, width=8); self.baud.insert(0, "115200"); self.baud.pack(side="left", padx=4)
        ttk.Label(top, text="Adresse (hex):").pack(side="left", padx=(10, 0))
        self.addr = ttk.Entry(top, width=5); self.addr.insert(0, "0x00"); self.addr.pack(side="left", padx=4)
        self.btn_conn = ttk.Button(top, text="Koble til", command=self.toggle_connect)
        self.btn_conn.pack(side="left", padx=10)

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=6, pady=4)
        self._tab_overview()
        self._tab_status()
        self._tab_regs()
        self._tab_firmware()
        self.cfgtab = ConfigTab(self.nb, self)
        self.nb.add(self.cfgtab, text="Konfigurasjon")
        self._tab_log()
        self.sb = ttk.Label(self, text="Ikke tilkoblet", relief="sunken", anchor="w")
        self.sb.pack(fill="x")

    @staticmethod
    def _ports():
        try:
            from serial.tools import list_ports
            return [p.device for p in list_ports.comports()]
        except Exception:  # noqa: BLE001
            return []

    # --- Oversikt ---
    def _tab_overview(self):
        f = ttk.Frame(self.nb, padding=10)
        self.nb.add(f, text="Oversikt")
        v = ttk.LabelFrame(f, text="Versjon / modul", padding=8)
        v.pack(fill="x")
        self.lbl = {}
        for i, (k, t) in enumerate([("module", "Modul"), ("boot", "Boot"), ("run", "Run"), ("fpga", "FPGA")]):
            ttk.Label(v, text=t + ":").grid(row=0, column=2 * i, sticky="e", padx=(8, 2))
            self.lbl[k] = ttk.Label(v, text="–", width=12)
            self.lbl[k].grid(row=0, column=2 * i + 1, sticky="w")
        ttk.Button(v, text="Les versjon", command=self.read_version).grid(row=0, column=8, padx=12)

        c = ttk.LabelFrame(f, text="Effekttrinn", padding=8)
        c.pack(fill="x", pady=8)
        ttk.Button(c, text="Enable", command=self.enable).pack(side="left", padx=4)
        ttk.Button(c, text="Disable", command=self.disable).pack(side="left", padx=4)
        ttk.Label(c, text="Enable skriver 0x03 til MainOnOff og så ChannelOnOff for alle kanaler "
                          "(som originalprogrammet).").pack(side="left", padx=10)

        s = ttk.LabelFrame(f, text="Settpunkt per kanal", padding=8)
        s.pack(fill="x")
        self.sp_v, self.sp_p = [], []
        ttk.Label(s, text="Spenning [V] (×100)").grid(row=0, column=1)
        ttk.Label(s, text="Power level (×100)").grid(row=0, column=3)
        for ch in range(CHANNELS):
            ttk.Label(s, text=f"Kanal {ch + 1}").grid(row=ch + 1, column=0, padx=4, pady=2)
            ev = ttk.Entry(s, width=10); ev.grid(row=ch + 1, column=1)
            ttk.Button(s, text="Skriv", command=lambda c=ch: self.write_voltage(c)).grid(row=ch + 1, column=2, padx=4)
            ep = ttk.Entry(s, width=10); ep.grid(row=ch + 1, column=3)
            ttk.Button(s, text="Skriv", command=lambda c=ch: self.write_power(c)).grid(row=ch + 1, column=4, padx=4)
            self.sp_v.append(ev); self.sp_p.append(ep)

    # --- Status ---
    def _tab_status(self):
        f = ttk.Frame(self.nb, padding=6)
        self.nb.add(f, text="Status")
        bar = ttk.Frame(f); bar.pack(fill="x")
        ttk.Button(bar, text="Les alle parametere", command=self.read_status).pack(side="left")
        ttk.Checkbutton(bar, text="Auto (1 s)", variable=self.auto, command=self._auto_tick).pack(side="left", padx=10)
        cols = ("navn", "verdi", "enhet", "rå")
        self.tree = ttk.Treeview(f, columns=cols, show="headings", height=22)
        for c, w in zip(cols, (380, 120, 60, 120)):
            self.tree.heading(c, text=c); self.tree.column(c, width=w, anchor="w")
        sc = ttk.Scrollbar(f, command=self.tree.yview); self.tree.config(yscrollcommand=sc.set)
        self.tree.pack(side="left", fill="both", expand=True, pady=4); sc.pack(side="left", fill="y", pady=4)

    # --- Registre ---
    def _tab_regs(self):
        f = ttk.Frame(self.nb, padding=6)
        self.nb.add(f, text="Registre")
        sf = ttk.Frame(f); sf.pack(fill="x")
        ttk.Label(sf, text="Søk:").pack(side="left")
        self.q_entry = ttk.Entry(sf, width=34); self.q_entry.pack(side="left", padx=4)
        self.q_entry.bind("<Return>", lambda e: self.search())
        ttk.Button(sf, text="Søk", command=self.search).pack(side="left")
        ttk.Label(sf, text="(del av navn, f.eks. 'Control_Request' eller 'Temperature')").pack(side="left", padx=8)
        self.rtree = ttk.Treeview(f, columns=("sti", "adr", "type", "rw"), show="headings", height=12)
        for c, w in zip(("sti", "adr", "type", "rw"), (520, 100, 70, 40)):
            self.rtree.heading(c, text=c); self.rtree.column(c, width=w, anchor="w")
        self.rtree.pack(fill="both", expand=True, pady=4)
        self.rtree.bind("<<TreeviewSelect>>", lambda e: self._sel())
        self.rdesc = ttk.Label(f, text="", wraplength=900, justify="left"); self.rdesc.pack(fill="x")
        rf = ttk.Frame(f); rf.pack(fill="x", pady=4)
        ttk.Button(rf, text="Les valgt", command=self.read_sel).pack(side="left")
        ttk.Label(rf, text="Verdi:").pack(side="left", padx=(10, 2))
        self.rval = ttk.Entry(rf, width=18); self.rval.pack(side="left")
        ttk.Button(rf, text="Skriv valgt", command=self.write_sel).pack(side="left", padx=6)
        self.rres = ttk.Label(rf, text=""); self.rres.pack(side="left", padx=10)
        rw = ttk.LabelFrame(f, text="Rå tilgang (adresse, lengde i byte, data hex – little-endian)", padding=6)
        rw.pack(fill="x", pady=4)
        ttk.Label(rw, text="Adresse:").pack(side="left")
        self.raddr = ttk.Entry(rw, width=12); self.raddr.insert(0, "0x00010004"); self.raddr.pack(side="left", padx=4)
        ttk.Label(rw, text="Lengde:").pack(side="left")
        self.rlen = ttk.Entry(rw, width=6); self.rlen.insert(0, "16"); self.rlen.pack(side="left", padx=4)
        ttk.Button(rw, text="Les", command=self.raw_read).pack(side="left", padx=4)
        ttk.Label(rw, text="Data:").pack(side="left", padx=(10, 2))
        self.rdata = ttk.Entry(rw, width=24); self.rdata.pack(side="left")
        ttk.Button(rw, text="Skriv", command=self.raw_write).pack(side="left", padx=4)
        self.rawout = ttk.Label(rw, text="", wraplength=500); self.rawout.pack(side="left", padx=8)

    # ---------------- Firmware ----------------
    def _tab_firmware(self):
        f = ttk.Frame(self.nb, padding=8)
        self.nb.add(f, text="Firmware")
        ttk.Label(f, foreground="#b00020", wraplength=920, justify="left", text=(
            "ADVARSEL: Feil under firmware-oppdatering kan gjøre kortet ubrukelig. Funksjonene er utledet "
            "fra originalprogrammet, men er ikke testet mot ekte kort. Ikke koble fra USB eller slå av "
            "strømmen underveis. Lesing og verifisering er trygt og kan brukes uten å huke av under.")).pack(fill="x")
        ttk.Checkbutton(f, text="Jeg forstår risikoen – aktiver sletting, programmering og moduskifte",
                        variable=self.risk).pack(anchor="w", pady=4)

        m = ttk.LabelFrame(f, text="MCU", padding=6)
        m.pack(fill="x", pady=3)
        r = ttk.Frame(m); r.pack(fill="x")
        ttk.Button(r, text="Velg fil (.srec / .bin) …", command=self.mcu_pick).pack(side="left")
        self.mcu_file = ttk.Label(r, text="(ingen fil)"); self.mcu_file.pack(side="left", padx=8)
        self.mcu_info = ttk.Label(m, text="", justify="left", wraplength=920); self.mcu_info.pack(fill="x", pady=2)
        r = ttk.Frame(m); r.pack(fill="x", pady=2)
        ttk.Button(r, text="Les modus", command=self.mcu_get_mode).pack(side="left")
        self.mcu_mode = ttk.Combobox(r, width=12, state="readonly", values=list(F.MODE_NAMES.values()))
        self.mcu_mode.current(1); self.mcu_mode.pack(side="left", padx=6)
        ttk.Button(r, text="Sett modus", command=self.mcu_set_mode).pack(side="left")
        ttk.Button(r, text="Les kortets ID", command=self.mcu_ident).pack(side="left", padx=(12, 0))
        ttk.Button(r, text="Les kortets versjoner", command=self.mcu_versions).pack(side="left", padx=4)
        self.mcu_mode_lbl = ttk.Label(r, text="modus: –"); self.mcu_mode_lbl.pack(side="left", padx=10)
        r = ttk.Frame(m); r.pack(fill="x", pady=2)
        ttk.Label(r, text="Ny FileID (1–15 tegn):").pack(side="left")
        self.mcu_newid = ttk.Entry(r, width=20); self.mcu_newid.pack(side="left", padx=4)
        ttk.Button(r, text="Skriv ID og valider", command=self.mcu_write_id).pack(side="left", padx=4)
        ttk.Label(r, text="(skriver bare header-siden; for kort der RUN forventer en annen BOOT-ID)").pack(side="left", padx=6)
        r = ttk.Frame(m); r.pack(fill="x", pady=2)
        for text, cmd in (("Slett", self.mcu_erase), ("Programmer", self.mcu_program),
                          ("Verifiser", self.mcu_verify_btn), ("CRC + valider", self.mcu_crc)):
            ttk.Button(r, text=text, command=cmd).pack(side="left", padx=2)
        self.mcu_vchk = tk.BooleanVar(value=False)
        ttk.Checkbutton(r, text="Verifiser før validering", variable=self.mcu_vchk).pack(side="left", padx=10)
        ttk.Button(r, text="Automatisk oppdatering", command=self.mcu_auto).pack(side="left", padx=6)

        g = ttk.LabelFrame(f, text="FPGA", padding=6)
        g.pack(fill="x", pady=3)
        r = ttk.Frame(g); r.pack(fill="x")
        ttk.Button(r, text="Velg fil (.bin) …", command=self.fpga_pick).pack(side="left")
        self.fpga_file = ttk.Label(r, text="(ingen fil)"); self.fpga_file.pack(side="left", padx=8)
        r = ttk.Frame(g); r.pack(fill="x", pady=2)
        ttk.Button(r, text="Les modus", command=self.fpga_get_mode).pack(side="left")
        ttk.Button(r, text="Programmeringsmodus PÅ", command=lambda: self.fpga_set_mode(1)).pack(side="left", padx=4)
        ttk.Button(r, text="AV", command=lambda: self.fpga_set_mode(0)).pack(side="left")
        self.fpga_mode_lbl = ttk.Label(r, text="modus: –"); self.fpga_mode_lbl.pack(side="left", padx=10)
        r = ttk.Frame(g); r.pack(fill="x", pady=2)
        for text, cmd in (("Slett", self.fpga_erase), ("Programmer", self.fpga_program),
                          ("Verifiser", self.fpga_verify_btn), ("Sjekk CRC", self.fpga_crc)):
            ttk.Button(r, text=text, command=cmd).pack(side="left", padx=2)
        self.fpga_vchk = tk.BooleanVar(value=False)
        ttk.Checkbutton(r, text="Verifiser etter programmering", variable=self.fpga_vchk).pack(side="left", padx=10)
        ttk.Button(r, text="Automatisk oppdatering", command=self.fpga_auto).pack(side="left", padx=6)

        o = ttk.Frame(f); o.pack(fill="x", pady=2)
        ttk.Label(o, text="Pause mellom blokker [ms]:").pack(side="left")
        self.fw_pause = ttk.Spinbox(o, from_=0, to=2000, increment=10, width=6)
        self.fw_pause.set(20); self.fw_pause.pack(side="left", padx=4)
        ttk.Label(o, text="Del opp hver ramme i biter av [byte] (0 = ikke):").pack(side="left", padx=(14, 0))
        self.fw_piece = ttk.Combobox(o, width=5, values=["0", "512", "256", "128", "64", "32"]); self.fw_piece.set("512")
        self.fw_piece.pack(side="left", padx=4)
        ttk.Label(o, text="pause [ms]:").pack(side="left")
        self.fw_pacedelay = ttk.Spinbox(o, from_=0, to=100, width=4); self.fw_pacedelay.set(3)
        self.fw_pacedelay.pack(side="left", padx=4)
        ttk.Label(o, text="Start ved blokk (avansert):").pack(side="left", padx=(14, 0))
        self.fw_start = ttk.Spinbox(o, from_=1, to=2000, increment=1, width=5)
        self.fw_start.set(1); self.fw_start.pack(side="left", padx=4)
        self.fw_reerase = tk.BooleanVar(value=True)
        ttk.Checkbutton(o, text="Slett blokken først", variable=self.fw_reerase).pack(side="left")
        o3 = ttk.Frame(f); o3.pack(fill="x", pady=2)
        self.fw_skipmark = tk.BooleanVar(value=False)
        ttk.Checkbutton(o3, text="La markørområdet (byte 208–223) stå slettet ved programmering (eksperiment)",
                        variable=self.fw_skipmark).pack(side="left")
        ttk.Label(o3, text="Slutt ved blokk (0 = til slutt):").pack(side="left", padx=(14, 0))
        self.fw_end = ttk.Spinbox(o3, from_=0, to=2000, width=5); self.fw_end.set(0); self.fw_end.pack(side="left", padx=4)
        o2 = ttk.Frame(f); o2.pack(fill="x", pady=2)
        self.fw_auto = tk.BooleanVar(value=True)
        ttk.Checkbutton(o2, text="Gjenopprett automatisk ved hengning (USB-reset), maks", variable=self.fw_auto).pack(side="left")
        self.fw_maxrec = ttk.Spinbox(o2, from_=1, to=100, width=4); self.fw_maxrec.set(30)
        self.fw_maxrec.pack(side="left", padx=4)
        ttk.Label(o2, text="ganger (krever udev-regelen i README)").pack(side="left")
        pr = ttk.Frame(f); pr.pack(fill="x", pady=4)
        self.fw_bar = ttk.Progressbar(pr, length=420); self.fw_bar.pack(side="left")
        self.fw_lbl = ttk.Label(pr, text=""); self.fw_lbl.pack(side="left", padx=8)
        ttk.Button(pr, text="Avbryt", command=self.cancel_flag.set).pack(side="left")
        self.fwlog = tk.Text(f, height=9, font=("TkFixedFont", 9)); self.fwlog.pack(fill="both", expand=True)

    def ui(self, fn):
        self.q.put((lambda _: fn(), None, None))

    def fw_log(self, s):
        self.fwlog.insert("end", s + "\n"); self.fwlog.see("end"); self.logline(s)

    def set_progress(self, done, total, text):
        self.fw_bar.config(maximum=max(total, 1), value=done)
        self.fw_lbl.config(text=text)

    def fw_job(self, fn, gated=True, confirm=None):
        if not self.need_link():
            return
        if gated and not self.risk.get():
            messagebox.showinfo("Låst", "Huk av «Jeg forstår risikoen» for å aktivere dette."); return
        mm = modemmanager_active() if gated else None
        if mm and not messagebox.askyesno(
                "ModemManager kjører", MM_WARN + "\n\nFortsette likevel?", icon="warning", default="no"):
            return
        if confirm and not messagebox.askyesno("Bekreft", confirm, icon="warning", default="no"):
            return
        self.cancel_flag.clear()
        self.set_progress(0, 1, "Starter …")
        link = self.link
        link.pace_bytes = self._int(self.fw_piece.get(), 0)
        link.pace_delay = self._int(self.fw_pacedelay.get(), 3) / 1000.0
        self._opt_pause = self._int(self.fw_pause.get(), 0) / 1000.0   # leses her (hovedtråden), ikke i jobben
        self._opt_recover = self._int(self.fw_maxrec.get(), 0) if self.fw_auto.get() else 0
        self._opt_skip = ((208, 224),) if self.fw_skipmark.get() else ()
        old_log, link.log = link.log, (lambda d, b: None)
        log = lambda s: self.ui(lambda: self.fw_log(s))
        prog = lambda d, t, s: self.ui(lambda: self.set_progress(d, t, s))

        pre = ([r for r in self.regmap.group("Parameters") if "InputVoltage" in r["p"]]
               if (gated and self.regmap) else [])

        def work():
            try:
                if gated:
                    log("Før start: ModemManager " + ("KJØRER" if mm else "kjører ikke"))
                if gated:
                    try:
                        v = link.version_info()
                        log(f"Før start: kortet kjører RUN {v['run_version']} ({v['run_date']} {v['run_time']}), "
                            f"BOOT {v['boot_version']} ({v['boot_date']})")
                    except Exception as e:  # noqa: BLE001
                        log(f"Før start: kunne ikke lese versjoner: {e}")
                for r in pre:                       # forsyningsspenninger, til feilsøking
                    try:
                        v = decode_value(r, link.read(r["a"], r.nbytes))
                        k, unit = scale_for(r["p"])
                        log(f"Før start: {r['p'].split('.', 1)[1]} = {v / k:.2f} {unit}")
                    except Exception as e:  # noqa: BLE001
                        log(f"Før start: kunne ikke lese {r['p']}: {e}")
                fn(log, prog, self.cancel_flag.is_set)
                return ("ok", None)
            except Exception as e:  # noqa: BLE001
                return ("err", e, traceback.format_exc())
            finally:
                link.log = old_log
                link.pace_bytes = 0

        def done(res):
            if res[0] == "err":
                blk = getattr(res[1], "block", None)
                if blk is not None:                    # foreslå gjenopptakelse automatisk
                    self.fw_start.set(blk + 1); self.fw_reerase.set(True)
                    self.fw_log(f"«Start ved blokk» er satt til {blk + 1} (slett blokken først). "
                                "Slå strømmen av/på, trykk «Les modus», og trykk «Programmer».")
                self.fw_log(f"FEIL: {res[1]}"); self.status(f"Feil: {res[1]}")
                self.fw_log(res[2].strip())
                messagebox.showerror("Firmware", str(res[1]))
            else:
                self.status("Ferdig")
        self.run(work, done)

    # --- MCU ---
    def mcu_pick(self):
        path = filedialog.askopenfilename(filetypes=[("MCU-firmware", "*.srec *.SREC *.bin *.BIN"), ("Alle", "*")])
        if not path:
            return
        try:
            raw = F.load_mcu_image(path)
            h0 = F.parse_header(raw)
            final = F.finalize_header(raw)
            h = F.parse_header(final)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Kunne ikke lese filen", str(e)); return
        self.mcu_img, self.mcu_hdr = final, h
        self.mcu_file.config(text=path.split("/")[-1])
        code_off = h.code_address - h.header_address
        crc_ok = "stemmer" if h0.crc16 == h.crc16 else f"var 0x{h0.crc16:04X} i filen – oppdatert"
        self.mcu_info.config(text=(
            f"Type: {'Run' if h.image_type == 0 else 'Boot'}   Versjon: {'.'.join(map(str, h.version))}   "
            f"FileID: {h.file_id}   Modul: {h.module_id}\n"
            f"Header 0x{h.header_address:X}   Code 0x{h.code_address:X}   Sektor {h.first_sector}–"
            f"{h.first_sector + h.num_sectors - 1}   Ext 0x{h.extension:02X}   Størrelse {len(final)} byte   "
            f"CRC16 0x{h.crc16:04X} ({crc_ok})   kode fra byte {code_off}"))
        self.fw_log(f"MCU-fil lastet: {path}")

    def _mcu_ready(self):
        if self.mcu_img is None:
            messagebox.showinfo("Velg fil", "Velg en MCU-firmwarefil først."); return None
        h = self.mcu_hdr
        if self.regmap and h.module_id and self.regmap.module not in h.module_id:
            if not messagebox.askyesno("Modul stemmer ikke",
                                       f"Filen er merket «{h.module_id}», men kortet er {self.regmap.module}.\n"
                                       "Fortsette likevel?", icon="warning", default="no"):
                return None
        return self.mcu_img

    def _mcu_text(self, what):
        h = self.mcu_hdr
        return (f"{what}\n\nBilde: {'Run' if h.image_type == 0 else 'Boot'} v{'.'.join(map(str, h.version))}\n"
                f"Sektor {h.first_sector}–{h.first_sector + h.num_sectors - 1}, adresse 0x{h.header_address:X}\n\n"
                "Ikke koble fra USB eller slå av strømmen underveis. Fortsette?")

    @staticmethod
    def _int(s, default=0):
        try:
            return int(float(str(s).replace(",", ".")))
        except ValueError:
            return default

    def _mcu(self, log, prog, cancel):
        u = F.McuUpdater(self.link, log, prog, cancel)
        u.pause = self._opt_pause
        u.flash_timeout = 3.0
        u.recover = self._opt_recover
        u.skip_ranges = self._opt_skip
        return u

    def mcu_versions(self):
        fv = F.file_version_text(self.mcu_img) if self.mcu_img is not None else None
        ft = ("BOOT" if self.mcu_hdr.image_type else "RUN") if self.mcu_hdr else None
        def fn(log, prog, cancel):
            v = self.link.version_info()
            log(f"Kortet: BOOT {v['boot_version']} ({v['boot_date']} {v['boot_time']}), "
                f"RUN {v['run_version']} ({v['run_date']} {v['run_time']})")
            if fv:
                log(f"Filen:  {ft} {fv}")
        self.fw_job(fn, gated=False)

    def mcu_write_id(self):
        img = self._mcu_ready()
        if img is None:
            return
        new_id = self.mcu_newid.get().strip()
        try:
            F.McuUpdater.check_file_id(new_id)
        except F.FirmwareError as e:
            messagebox.showerror("Ugyldig FileID", str(e)); return
        cur = self.mcu_hdr.file_id
        self.fw_job(lambda l, p, c: self._mcu(l, p, c).write_file_id_and_validate(img, new_id),
                    confirm=(f"Skrive header-siden på nytt med FileID «{new_id}» (filen har «{cur}») og kjøre CRC + "
                             "validering?\n\nKoden røres ikke. Bruk bare en ID du vet at den kjørende RUN-en "
                             "forventer (BOOT_FILE_ID i dens kildekode). Etter at RUN er oppdatert bør BOOT "
                             "skrives på nytt med den opprinnelige filen.\n\nIkke koble fra USB eller slå av "
                             "strømmen underveis."))

    def mcu_ident(self):
        want = self.mcu_hdr.module_id if self.mcu_hdr else None
        fid = self.mcu_hdr.file_id if self.mcu_hdr else None
        def fn(log, prog, cancel):
            i = self.link.identity()
            log(f"Kortet: ModuleArticleNumber = {i['article']!r}, ModuleIDNumber = {i['module_id_number']!r}, "
                f"Internals.ModuleID = {i['module_id_byte']}")
            if want is None:
                log("Velg en MCU-fil for å sammenligne med filens ID."); return
            log(f"Filen:  ModuleID = {want!r}, FileID = {fid!r}")
            for name, val in (("ModuleArticleNumber", i["article"]), ("ModuleIDNumber", i["module_id_number"])):
                log(f"  {name}: " + ("stemmer med filens ModuleID" if val == want else
                                      f"STEMMER IKKE (kort {val!r} / fil {want!r})"))
        self.fw_job(fn, gated=False)

    def mcu_get_mode(self):
        def fn(log, prog, cancel):
            m = self._mcu(log, prog, cancel).get_mode()
            self.ui(lambda: self.mcu_mode_lbl.config(text=f"modus: {F.MODE_NAMES.get(m, m)}"))
        self.fw_job(fn, gated=False)

    def mcu_set_mode(self):
        names = list(F.MODE_NAMES.values())
        mode = names.index(self.mcu_mode.get())
        def fn(log, prog, cancel):
            u = self._mcu(log, prog, cancel)
            u.set_mode(mode)
            m = u.get_mode()
            self.ui(lambda: self.mcu_mode_lbl.config(text=f"modus: {F.MODE_NAMES.get(m, m)}"))
        self.fw_job(fn, confirm=f"Bytte kortet til modus «{names[mode]}»? Kortet starter på nytt.")

    def mcu_erase(self):
        img = self._mcu_ready()
        if img is not None:
            self.fw_job(lambda l, p, c: self._mcu(l, p, c).erase_image(img), confirm=self._mcu_text("SLETT flash-sektorer"))

    def mcu_program(self):
        img = self._mcu_ready()
        if img is not None:
            start = max(0, self._int(self.fw_start.get(), 1) - 1)
            what = "PROGRAMMER flash" + (f" fra blokk {start + 1} (hopper over tidligere blokker)" if start else "")
            re = bool(start) and self.fw_reerase.get()
            end = self._int(self.fw_end.get(), 0)
            self.fw_job(lambda l, p, c: self._mcu(l, p, c).program_image(img, start_block=start, reerase_first=re,
                                                                          end_block=end or None),
                        confirm=self._mcu_text(what))

    def mcu_verify_btn(self):
        img = self._mcu_ready()
        if img is not None:
            def fn(l, p, c):
                if self._mcu(l, p, c).verify_image(img):
                    raise F.FirmwareError("verifisering feilet")
            self.fw_job(fn, gated=False)

    def mcu_crc(self):
        img = self._mcu_ready()
        if img is not None:
            self.fw_job(lambda l, p, c: self._mcu(l, p, c).check_crc_and_validate(img),
                        confirm=self._mcu_text("SJEKK CRC og VALIDER koden"))

    def mcu_auto(self):
        img = self._mcu_ready()
        if img is not None:
            v = self.mcu_vchk.get()
            self.fw_job(lambda l, p, c: self._mcu(l, p, c).auto(img, verify=v),
                        confirm=self._mcu_text("AUTOMATISK OPPDATERING: bytter modus, sletter, programmerer, "
                                               "sjekker CRC, validerer og starter på nytt."))

    # --- FPGA ---
    def fpga_pick(self):
        path = filedialog.askopenfilename(filetypes=[("FPGA-fil", "*.bin *.BIN"), ("Alle", "*")])
        if not path:
            return
        with open(path, "rb") as fh:
            self.fpga_img = fh.read()
        self.fpga_file.config(text=f"{path.split('/')[-1]}   {len(self.fpga_img)} byte   "
                                   f"CRC16 0x{F.FpgaUpdater.file_crc(self.fpga_img):04X}")
        self.fw_log(f"FPGA-fil lastet: {path}")

    def _fpga(self, log, prog, cancel):
        u = F.FpgaUpdater(self.link, log, prog, cancel)
        u.pause = self._opt_pause
        return u

    def _fpga_ready(self):
        if not self.fpga_img:
            messagebox.showinfo("Velg fil", "Velg en FPGA-fil først."); return None
        return self.fpga_img

    def _fpga_text(self, what):
        return (f"{what}\n\nFil: {len(self.fpga_img)} byte, CRC16 0x{F.FpgaUpdater.file_crc(self.fpga_img):04X}\n\n"
                "Ikke koble fra USB eller slå av strømmen underveis. Fortsette?")

    def fpga_get_mode(self):
        def fn(l, p, c):
            m = self._fpga(l, p, c).get_mode()
            self.ui(lambda: self.fpga_mode_lbl.config(text=f"modus: {m} ({'programmering' if m == 1 else 'normal'})"))
        self.fw_job(fn, gated=False)

    def fpga_set_mode(self, mode):
        def fn(l, p, c):
            u = self._fpga(l, p, c); u.set_mode(mode); m = u.get_mode()
            self.ui(lambda: self.fpga_mode_lbl.config(text=f"modus: {m}"))
        self.fw_job(fn, confirm=f"Sette FPGA-programmeringsmodus {'PÅ' if mode else 'AV'}?")

    def fpga_erase(self):
        if self._fpga_ready() is not None:
            self.fw_job(lambda l, p, c: self._fpga(l, p, c).erase(), confirm=self._fpga_text("SLETT FPGA-flash"))

    def fpga_program(self):
        img = self._fpga_ready()
        if img is not None:
            self.fw_job(lambda l, p, c: self._fpga(l, p, c).program(img), confirm=self._fpga_text("PROGRAMMER FPGA-flash"))

    def fpga_verify_btn(self):
        img = self._fpga_ready()
        if img is not None:
            def fn(l, p, c):
                if self._fpga(l, p, c).verify(img) is not None:
                    raise F.FirmwareError("verifisering feilet")
            self.fw_job(fn, gated=False)

    def fpga_crc(self):
        img = self._fpga_ready()
        if img is not None:
            def fn(l, p, c):
                if not self._fpga(l, p, c).check_crc(img):
                    raise F.FirmwareError("CRC stemmer ikke")
            self.fw_job(fn, gated=False)

    def fpga_auto(self):
        img = self._fpga_ready()
        if img is not None:
            v = self.fpga_vchk.get()
            self.fw_job(lambda l, p, c: self._fpga(l, p, c).auto(img, verify=v),
                        confirm=self._fpga_text("AUTOMATISK FPGA-OPPDATERING: programmeringsmodus, slett, "
                                                "programmer, sjekk CRC, avslutt programmeringsmodus."))

    def _tab_log(self):
        f = ttk.Frame(self.nb, padding=6)
        self.nb.add(f, text="Logg")
        self.log = tk.Text(f, height=20, font=("TkFixedFont", 9))
        self.log.pack(fill="both", expand=True)

    # ---------------- tilkobling ----------------
    def toggle_connect(self):
        if self.link and self.busy.locked():
            messagebox.showwarning("Opptatt", "En jobb pågår. Trykk Avbryt og vent til den er ferdig "
                                   "før du kobler fra – ellers mister du feilmeldingen og risikerer et "
                                   "halvferdig kort.")
            return
        if self.link:
            self.cfgtab.reset()
            self.link.close(); self.link = None
            self.btn_conn.config(text="Koble til"); self.status("Frakoblet"); return
        try:
            address = int(self.addr.get(), 0)
            link = BoardLink(self.port.get().strip(), int(self.baud.get()), address,
                             log=lambda d, b: self.after(0, self.logline, f"{d}: {b.hex(' ')}"))
            link.open()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Tilkobling feilet", str(e)); return
        self.link = link
        if modemmanager_active():
            self.logline("ADVARSEL: " + MM_WARN.replace("\n", " "))
        self.btn_conn.config(text="Koble fra")
        self.status("Tilkoblet – identifiserer modul …")
        self.run(link.module_pn, self._got_module)

    def _got_module(self, pn):
        self.cfgtab.reset()
        if pn in MODULES:
            self.regmap = RegisterMap(pn)
            self.status(f"Tilkoblet. Modul {pn}")
        else:
            self.regmap = RegisterMap(MODULES[0])
            self.status(f"Ukjent modul '{pn}' – bruker {MODULES[0]} som standard")
            self.logline(f"ADVARSEL: ukjent modul '{pn}', registerkart {MODULES[0]} brukt")
        self.lbl["module"].config(text=pn or "?")

    def _need_map(self) -> bool:
        if not self.need_link():
            return False
        if self.regmap is None:
            messagebox.showinfo("Vent", "Modulen er ikke identifisert ennå."); return False
        return True

    # ---------------- Oversikt ----------------
    def read_version(self):
        if not self.need_link(): return
        self.run(self.link.versions, lambda v: [self.lbl[k].config(text=v[k]) for k in ("boot", "run", "fpga")])

    def enable(self):
        if not self._need_map(): return
        if not messagebox.askyesno("Bekreft", "Slå på effekttrinnene (MainOnOff = 0x03 og alle kanaler)?"):
            return
        rm, link = self.regmap, self.link
        def job():
            link.write(rm.get("Control_Request.MainOnOff")["a"], b"\x03")
            time.sleep(0.1)
            for ch in range(CHANNELS):
                r = rm.get(f"Control_Request.DriverChannelsControl[{ch}].ChannelOnOff")
                if r: link.write(r["a"], b"\x03")
        self.run(job, lambda _: self.status("Enable sendt"))

    def disable(self):
        if not self._need_map(): return
        rm, link = self.regmap, self.link
        self.run(lambda: link.write(rm.get("Control_Request.MainOnOff")["a"], b"\x00"),
                 lambda _: self.status("Disable sendt"))

    def _write_setpoint(self, path, entry, size, scale=100.0):
        if not self._need_map(): return
        r = self.regmap.get(path)
        if not r:
            messagebox.showinfo("Ikke støttet", f"{path} finnes ikke i registerkartet for {self.regmap.module}.")
            return
        try:
            val = int(round(float(entry.get().replace(",", ".")) * scale))
        except ValueError:
            messagebox.showerror("Ugyldig verdi", "Skriv et tall."); return
        link = self.link
        self.run(lambda: link.write_uint(r["a"], val, size), lambda _: self.status(f"Skrev {path} = {val}"))

    def write_voltage(self, ch):
        if not self._need_map(): return
        if self.regmap.module == "R7682075":
            path, size = f"Internals.DriverChannelsInternals[{ch}].targetOutputVoltage", 2
        else:
            path, size = f"Control_Request.DriverChannelsControl[{ch}].VoltageSetpoint", 4
        self._write_setpoint(path, self.sp_v[ch], size)

    def write_power(self, ch):
        self._write_setpoint(f"Control_Request.DriverChannelsControl[{ch}].PowerLevel", self.sp_p[ch], 2)

    # ---------------- Status ----------------
    def read_status(self):
        if not self._need_map(): return
        rm, link = self.regmap, self.link
        regs = [r for r in rm.group("Parameters") if r["rw"] != "W"]
        def job():
            rows = []
            for r in regs:
                try:
                    raw = link.read(r["a"], r.nbytes)
                    v = decode_value(r, raw)
                    k, unit = scale_for(r["p"])
                    shown = round(v / k, 3) if isinstance(v, int) and k != 1.0 else v
                    rows.append((r["p"].split(".", 1)[1], shown, unit, v))
                except ProtocolError as e:
                    rows.append((r["p"].split(".", 1)[1], "feil", "", str(e)[:40]))
            return rows
        self.run(job, self._fill_status)

    def _fill_status(self, rows):
        self.tree.delete(*self.tree.get_children())
        for r in rows:
            self.tree.insert("", "end", values=r)
        self.status(f"Leste {len(rows)} parametere")
        if self.auto.get():
            self.after(1000, self._auto_tick)

    def _auto_tick(self):
        if self.auto.get() and self.link and not self.busy.locked():
            self.read_status()

    # ---------------- Registre ----------------
    def search(self):
        if self.regmap is None:
            messagebox.showinfo("Vent", "Koble til først (modulen bestemmer registerkartet)."); return
        self.rtree.delete(*self.rtree.get_children())
        for r in self.regmap.search(self.q_entry.get()):
            self.rtree.insert("", "end", iid=r["p"], values=(r["p"], f"0x{r['a']:08X}", r["t"] or "", r["rw"]))

    def _sel(self):
        s = self.rtree.selection()
        if s:
            r = self.regmap.get(s[0])
            self.rdesc.config(text=(r["d"] or "") + (f"   NamedValues: {r['nv']}" if r["nv"] else ""))

    def _selected(self):
        s = self.rtree.selection()
        if not s:
            messagebox.showinfo("Velg", "Velg et register i listen."); return None
        return self.regmap.get(s[0])

    def read_sel(self):
        if not self._need_map(): return
        r = self._selected()
        if not r: return
        link = self.link
        def job():
            raw = link.read(r["a"], r.nbytes)
            return decode_value(r, raw), raw
        self.run(job, lambda res: self.rres.config(text=f"{res[0]}  (0x{res[0]:X})" if isinstance(res[0], int)
                                                   else f"{res[0]}   [{res[1].hex(' ')}]"))

    def write_sel(self):
        if not self._need_map(): return
        r = self._selected()
        if not r: return
        if r["rw"] == "R":
            messagebox.showinfo("Skrivebeskyttet", "Registeret er skrivebeskyttet."); return
        try:
            val = int(self.rval.get(), 0)
        except ValueError:
            messagebox.showerror("Ugyldig verdi", "Skriv heltall (desimal eller 0x…)."); return
        if not messagebox.askyesno("Bekreft skriving", f"Skrive {val} til\n{r['p']} (0x{r['a']:08X})?"):
            return
        link = self.link
        def job():
            cur = link.read(r["a"], r.nbytes) if r.is_bitfield else None
            link.write(r["a"], encode_value(r, val, cur))
        self.run(job, lambda _: self.status(f"Skrev {r['p']} = {val}"))

    def raw_read(self):
        if not self.need_link(): return
        try:
            a, n = int(self.raddr.get(), 0), int(self.rlen.get(), 0)
        except ValueError:
            messagebox.showerror("Ugyldig", "Adresse/lengde må være tall."); return
        link = self.link
        self.run(lambda: link.read(a, n), lambda b: self.rawout.config(text=b.hex(" ") + "   " + repr(b[:64])))

    def raw_write(self):
        if not self.need_link(): return
        try:
            a = int(self.raddr.get(), 0)
            data = bytes.fromhex(self.rdata.get())
        except ValueError:
            messagebox.showerror("Ugyldig", "Adresse må være tall og data hex (f.eks. '03' eller '10 27')."); return
        if not messagebox.askyesno("Bekreft skriving", f"Skrive {data.hex(' ')} til 0x{a:08X}?"):
            return
        link = self.link
        self.run(lambda: link.write(a, data), lambda _: self.status("Rå skriving sendt"))


def main():
    App().mainloop()
