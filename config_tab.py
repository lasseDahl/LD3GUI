"""Fanen «Konfigurasjon»: feil/varsel (EW) og kanalkonfigurasjon med grenseverdier."""
from __future__ import annotations

import dataclasses
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Optional

from . import config as C

CHANGED_BG = "#fff2a8"
LIMIT_FG = "#9a3b00"


def _scroll_area(parent):
    canvas = tk.Canvas(parent, highlightthickness=0)
    vsb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
    inner = ttk.Frame(canvas)
    inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.create_window((0, 0), window=inner, anchor="nw")
    canvas.configure(yscrollcommand=vsb.set)
    canvas.pack(side="left", fill="both", expand=True)
    vsb.pack(side="right", fill="y")

    def wheel(e):
        canvas.yview_scroll(-1 if (e.num == 4 or getattr(e, "delta", 0) > 0) else 1, "units")
    canvas.bind("<Enter>", lambda e: [canvas.bind_all(s, wheel) for s in ("<Button-4>", "<Button-5>", "<MouseWheel>")])
    canvas.bind("<Leave>", lambda e: [canvas.unbind_all(s) for s in ("<Button-4>", "<Button-5>", "<MouseWheel>")])
    return inner


class ConfigTab(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent)
        self.app = app
        self.ew: Optional[C.EwConfig] = None
        self.ed: Optional[C.ConfigEditor] = None
        self._key = None
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True)
        self.ew_page, self.cfg_page = ttk.Frame(self.nb, padding=4), ttk.Frame(self.nb, padding=4)
        self.nb.add(self.ew_page, text="Feil/varsel (EW)")
        self.nb.add(self.cfg_page, text="Kanalkonfigurasjon (grenseverdier)")
        self.ew_rows: list[dict] = []
        self.ew_loaded: list[C.EwEntry] = []
        self.cfg_rows: list[dict] = []
        self.cfg_loaded: dict[str, dict[str, int]] = {}
        self._build_ew()
        self._build_cfg()

    # ------------------------------------------------------------------ felles
    def reset(self):
        """Kalles når kortet/modulen byttes."""
        self.ew = self.ed = self._key = None
        self.ew_loaded, self.cfg_loaded = [], {}
        for w in list(self.ew_table.winfo_children()) + list(self.cfg_table.winfo_children()):
            w.destroy()
        self.ew_rows, self.cfg_rows = [], []

    def _ensure(self) -> bool:
        app = self.app
        if not app.need_link():
            return False
        if app.regmap is None:
            messagebox.showinfo("Vent", "Modulen er ikke identifisert ennå."); return False
        key = (id(app.link), app.regmap.module)
        if key != self._key:
            self.reset()
            try:
                self.ew, self.ed = C.EwConfig(app.link, app.regmap), C.ConfigEditor(app.link, app.regmap)
            except C.ConfigError as e:
                messagebox.showerror("Registerkart", str(e)); return False
            self._key = key
            self.cfg_group["values"] = list(self.ed.groups)
            self.cfg_group.set(next(iter(self.ed.groups)))
        return True

    def _job(self, fn, ok):
        def work():
            try:
                return ("ok", fn())
            except Exception as e:  # noqa: BLE001
                return ("err", e)

        def done(res):
            if res[0] == "err":
                self.app.status(f"Feil: {res[1]}"); self.app.logline(f"FEIL: {res[1]}")
                messagebox.showerror("Konfigurasjon", str(res[1]))
            else:
                ok(res[1])
        self.app.run(work, done)

    # ================================================================== EW-siden
    def _build_ew(self):
        p = self.ew_page
        bar = ttk.Frame(p); bar.pack(fill="x")
        ttk.Button(bar, text="Les alt", command=self.ew_read).pack(side="left")
        ttk.Button(bar, text="Skriv endringer", command=self.ew_write).pack(side="left", padx=6)
        ttk.Button(bar, text="Oppdater status", command=self.ew_status).pack(side="left")
        self.ew_auto = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Auto (2 s)", variable=self.ew_auto, command=self._ew_auto_tick).pack(side="left", padx=6)
        self.ew_raw = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Rå verdier (s16)", variable=self.ew_raw, command=self._ew_toggle_raw).pack(side="left", padx=6)
        self.ew_hide = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Skjul ubrukte", variable=self.ew_hide, command=self._ew_layout).pack(side="left")
        self.ew_fnedit = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Function kan endres (avansert)", variable=self.ew_fnedit,
                        command=self._ew_layout).pack(side="left", padx=6)
        ttk.Label(bar, text="Vis:").pack(side="left", padx=(10, 2))
        self.ew_filter = ttk.Combobox(bar, width=9, state="readonly",
                                      values=["Alle", "Kanal 1", "Kanal 2", "Kanal 3", "Kanal 4", "Generelt"])
        self.ew_filter.set("Alle"); self.ew_filter.pack(side="left")
        self.ew_filter.bind("<<ComboboxSelected>>", lambda e: self._ew_layout())
        ttk.Label(p, foreground="#555", wraplength=1000, justify="left", text=(
            "Hver post overvåker én parameter. Hak av hvilke terskler som er aktive (LF = lav feil, LV = lav varsel, "
            "HV = høy varsel, HF = høy feil). Gule felt er endret og ikke skrevet. Terskler vises i fysisk enhet etter "
            "samme regel som originalprogrammet (Function-byte); «Rå verdier» viser s16-tallene som ligger i kortet. "
            "En sikkerhetskopi av verdiene lagres i ~/.kluizdriver/backup før hver skriving.")).pack(fill="x", pady=2)
        head = ttk.Frame(p); head.pack(fill="x")
        self.ew_head = head
        box = ttk.Frame(p); box.pack(fill="both", expand=True)
        self.ew_table = _scroll_area(box)

    EW_COLS = ("Parameter", "Verdi nå", "Status", "Fn", "LF", "LV", "HV", "HF",
               "Lav feil", "Lav varsel", "Høy varsel", "Høy feil", "Enhet", "")
    EW_W = (30, 9, 13, 5, 2, 2, 2, 2, 9, 9, 9, 9, 12, 2)

    def _ew_group(self, i: int) -> str:
        return f"Kanal {i // 12 + 1}" if i < 48 else "Generelt"

    def _ew_make_rows(self):
        for w in self.ew_table.winfo_children():
            w.destroy()
        for w in self.ew_head.winfo_children():
            w.destroy()
        for c, (t, w) in enumerate(zip(self.EW_COLS, self.EW_W)):
            ttk.Label(self.ew_head, text=t, width=w, anchor="w" if c in (0, 12) else "center",
                      font=("TkDefaultFont", 9, "bold")).grid(row=0, column=c, padx=1)
        self.ew_rows = []
        for i, e in enumerate(self.ew_loaded):
            r: dict = {"i": i}
            r["name"] = ttk.Label(self.ew_table, text=e.name, width=self.EW_W[0], anchor="w")
            r["live"] = ttk.Label(self.ew_table, text="–", width=self.EW_W[1], anchor="e")
            r["state"] = tk.Label(self.ew_table, text="–", width=self.EW_W[2], anchor="w")
            r["fn"] = tk.StringVar()
            r["fn_w"] = tk.Entry(self.ew_table, textvariable=r["fn"], width=self.EW_W[3], justify="center")
            r["bits"] = [tk.BooleanVar() for _ in C.EW_BITS]
            r["bit_w"] = [tk.Checkbutton(self.ew_table, variable=v, command=lambda i=i: self._ew_mark(i))
                          for v in r["bits"]]
            r["th"] = [tk.StringVar() for _ in range(4)]
            r["th_w"] = [tk.Entry(self.ew_table, textvariable=v, width=self.EW_W[8 + k], justify="right")
                         for k, v in enumerate(r["th"])]
            r["unit"] = ttk.Label(self.ew_table, text=C.unit_text(e.desc), width=self.EW_W[12], anchor="w")
            r["mod"] = tk.Label(self.ew_table, text="", width=2, fg="#b07000")
            r["warn"] = ""
            for v in (r["fn"], *r["th"]):
                v.trace_add("write", lambda *a, i=i: self._ew_mark(i))
            self.ew_rows.append(r)

    def _ew_render(self, i: int, e: C.EwEntry, loaded: C.EwEntry):
        """Fyller raden fra `e`; «uendret»-referansen er `loaded`."""
        r, raw = self.ew_rows[i], self.ew_raw.get()
        r["busy"] = True
        r["fn"].set(f"0x{e.function:02X}")
        for v, (_, bit) in zip(r["bits"], C.EW_BITS):
            v.set(bool(e.enable & bit))
        fmt = (lambda v: str(v)) if raw else (lambda v: C.ew_format(v, loaded.function))
        r["orig"] = [fmt(v) for v in loaded.thresholds]
        for var, val, orig_val in zip(r["th"], e.thresholds, loaded.thresholds):
            var.set(r["orig"][r["th"].index(var)] if val == orig_val else
                    (str(val) if raw else C.ew_format(val, e.function)))
        r["warn"] = loaded.scale_mismatch() or ""
        r["name"].config(foreground="#b00020" if r["warn"] else "")
        r["busy"] = False
        self._ew_mark(i)

    def _ew_mark(self, i: int):
        r = self.ew_rows[i]
        if r.get("busy") or "orig" not in r:
            return
        old, changed = self.ew_loaded[i], False
        for k, (w, v) in enumerate(zip(r["th_w"], r["th"])):
            diff = v.get() != r["orig"][k]
            w.config(bg=CHANGED_BG if diff else "white"); changed |= diff
        en = sum(bit for v, (_, bit) in zip(r["bits"], C.EW_BITS) if v.get())
        fn_diff = r["fn"].get().strip().lower() != f"0x{old.function:02x}"
        changed |= (en != (old.enable & 0x0F)) or fn_diff
        r["fn_w"].config(bg=CHANGED_BG if fn_diff else "white")
        r["mod"].config(text="●" if changed else "")
        r["changed"] = changed

    def _ew_layout(self):
        if not self.ew_rows:
            return
        flt, adv = self.ew_filter.get(), self.ew_fnedit.get()
        row = 0
        for i, r in enumerate(self.ew_rows):
            e = self.ew_loaded[i]
            show = (flt in ("Alle", self._ew_group(i))) and (e.used or adv or not self.ew_hide.get())
            widgets = [r["name"], r["live"], r["state"], r["fn_w"], *r["bit_w"], *r["th_w"], r["unit"], r["mod"]]
            for c, w in enumerate(widgets):
                (w.grid(row=row, column=c, padx=1, pady=0, sticky="w" if c in (0, 12) else "") if show else w.grid_remove())
            if show:
                row += 1
            editable = e.used or adv
            for w in (*r["bit_w"], *r["th_w"]):
                w.config(state="normal" if editable else "disabled")
            r["fn_w"].config(state="normal" if adv else "readonly")

    def _ew_fill(self, entries: list[C.EwEntry]):
        rebuild = len(entries) != len(self.ew_rows)
        self.ew_loaded = entries
        if rebuild:
            self._ew_make_rows()
        for i, e in enumerate(entries):
            self._ew_render(i, e, e)
        self._ew_layout()

    def _ew_row_entry(self, i: int, raw: bool) -> C.EwEntry:
        r, old = self.ew_rows[i], self.ew_loaded[i]
        try:
            function = int(r["fn"].get().strip(), 0)
            if not 0 <= function <= 255:
                raise ValueError
        except ValueError:
            raise ValueError(f"{old.name}: ugyldig Function «{r['fn'].get()}» (0x00–0xFF)") from None
        enable = (old.enable & 0xF0) | sum(bit for v, (_, bit) in zip(r["bits"], C.EW_BITS) if v.get())
        th = []
        for k, v in enumerate(r["th"]):
            if v.get() == r["orig"][k]:
                th.append(old.thresholds[k])                  # uendret: behold den rå verdien (ingen avrundingstap)
            else:
                try:
                    th.append(C.ew_parse(v.get(), function, raw))
                except ValueError as ex:
                    raise ValueError(f"{old.name} – {C.EW_BITS[k][0]}: {ex}") from None
        return dataclasses.replace(old, function=function, enable=enable, low_err=th[0], low_warn=th[1],
                                   high_warn=th[2], high_err=th[3])

    def _ew_toggle_raw(self):
        new_raw = self.ew_raw.get()
        try:
            cur = [self._ew_row_entry(i, not new_raw) for i in range(len(self.ew_rows))]
        except ValueError as e:
            self.ew_raw.set(not new_raw)
            messagebox.showerror("Ugyldig verdi", f"{e}\n\nRett opp eller les på nytt før du bytter visning."); return
        for i, e in enumerate(cur):
            self._ew_render(i, e, self.ew_loaded[i])

    # ---- lesing/skriving
    def ew_read(self):
        if not self._ensure():
            return
        if any(r.get("changed") for r in self.ew_rows) and not messagebox.askyesno(
                "Forkast endringer?", "Det finnes endringer som ikke er skrevet. Lese på nytt og forkaste dem?"):
            return
        ew = self.ew
        self._job(ew.read_all, lambda es: (self._ew_fill(es), self.app.status(f"Leste {len(es)} EW-poster"),
                                           self.ew_status()))

    def ew_status(self):
        if not self._ensure() or not self.ew_loaded:
            return
        ew = self.ew

        def ok(res):
            live, flags = res
            for r, e, v, f in zip(self.ew_rows, self.ew_loaded, live, flags):
                r["live"].config(text=C.ew_format(v, e.function) if e.used else str(v))
                txt = C.flag_text(f)
                r["state"].config(text=txt, fg="#1a7f1a" if f == 0 else ("#b00020" if f & 0xC9 else "#c26a00"))
        self._job(ew.read_status, ok)

    def _ew_auto_tick(self):
        if self.ew_auto.get() and self.app.link and self.ew_loaded and not self.app.busy.locked():
            self.ew_status()
        if self.ew_auto.get():
            self.after(2000, self._ew_auto_tick)

    def ew_write(self):
        if not self._ensure():
            return
        if not self.ew_loaded:
            messagebox.showinfo("Les først", "Trykk «Les alt» før du skriver."); return
        raw = self.ew_raw.get()
        try:
            new = [self._ew_row_entry(i, raw) for i in range(len(self.ew_rows))]
        except ValueError as e:
            messagebox.showerror("Ugyldig verdi", str(e)); return
        changed = [n for n, o in zip(new, self.ew_loaded) if n != o]
        if not changed:
            messagebox.showinfo("Ingen endringer", "Ingen poster er endret."); return
        lines, warns = [], []
        for n in changed:
            o = self.ew_loaded[n.index]
            parts = []
            if n.function != o.function:
                parts.append(f"Function 0x{o.function:02X} → 0x{n.function:02X}")
                warns.append(f"{n.name}: Function endres – bestemmer hva posten overvåker og hvordan tersklene tolkes")
            if n.enable != o.enable:
                parts.append(f"Enable 0x{o.enable:02X} → 0x{n.enable:02X}")
            for (nm, _), a, b in zip(C.EW_BITS, o.thresholds, n.thresholds):
                if a != b:
                    f = lambda v, fn=n.function: str(v) if raw else C.ew_format(v, fn)  # noqa: E731
                    parts.append(f"{nm} {f(a)} → {f(b)}")
            lines.append(f"• {n.name}: " + "; ".join(parts))
            warns += [f"{n.name}: {w}" for w in C.ew_order_warnings(n)]
            if n.scale_mismatch():
                warns.append(f"{n.name}: {n.scale_mismatch()}")
        msg = f"Skrive {len(changed)} endret(e) post(er)?\n\n" + "\n".join(lines[:25]) + ("\n…" if len(lines) > 25 else "")
        if warns:
            msg += "\n\nADVARSLER:\n" + "\n".join("⚠ " + w for w in warns[:10]) + "\n\nSkrive likevel?"
        if not messagebox.askyesno("Bekreft skriving", msg, icon="warning" if warns else "question", default="no"):
            return
        try:
            path = C.save_backup("ew", C.ew_backup_payload(self.ew_loaded))
            self.app.logline(f"EW-sikkerhetskopi: {path}")
        except OSError as e:
            if not messagebox.askyesno("Sikkerhetskopi feilet", f"{e}\n\nSkrive uten sikkerhetskopi?", default="no"):
                return
        ew = self.ew
        self._job(lambda: ew.write_changes(changed),
                  lambda es: (self._ew_fill(es), self.app.status(f"Skrev {len(changed)} EW-post(er) og leste tilbake"),
                              self.ew_status()))

    # ================================================================== Kanalkonfigurasjon
    def _build_cfg(self):
        p = self.cfg_page
        bar = ttk.Frame(p); bar.pack(fill="x")
        ttk.Label(bar, text="Gruppe:").pack(side="left")
        self.cfg_group = ttk.Combobox(bar, width=12, state="readonly")
        self.cfg_group.pack(side="left", padx=4)
        self.cfg_group.bind("<<ComboboxSelected>>", lambda e: self.cfg_show())
        ttk.Button(bar, text="Les gruppe", command=self.cfg_read).pack(side="left", padx=4)
        ttk.Button(bar, text="Skriv endringer", command=self.cfg_write).pack(side="left", padx=4)
        self.cfg_spare = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Vis reserve-felt", variable=self.cfg_spare, command=self.cfg_show).pack(side="left", padx=8)
        ttk.Label(p, foreground="#555", wraplength=1000, justify="left", text=(
            "Grenseverdier er merket «▲ grense». Verdier vises i fysisk enhet når registerkartet oppgir den. Å skrive til "
            "Configuration får kortets firmware til å kjøre ProcessConfigUpdate() og reinitialisere FPGA-en, så slå "
            "gjerne av effekttrinnene først. Hele gruppen skrives i én kommando, med bare de endrede feltene byttet ut. "
            "Om endringene overlever en omstart bestemmes av firmwaren; originalprogrammet har ingen lagre-knapp, så "
            "test det med en strømsyklus.")).pack(fill="x", pady=2)
        box = ttk.Frame(p); box.pack(fill="both", expand=True)
        self.cfg_table = _scroll_area(box)

    def _cfg_cur_group(self) -> Optional[str]:
        g = self.cfg_group.get()
        return g if (self.ed and g in self.ed.groups) else None

    def cfg_show(self):
        """Bygger tabellen for valgt gruppe (verdier fra siste lesing hvis finnes)."""
        if not self.ed:
            return
        g = self._cfg_cur_group()
        for w in self.cfg_table.winfo_children():
            w.destroy()
        self.cfg_rows = []
        if not g:
            return
        for c, (t, w) in enumerate(zip(("Felt", "Verdi", "Enhet", "Rå", "Beskrivelse / tolkning"), (34, 14, 6, 12, 70))):
            ttk.Label(self.cfg_table, text=t, width=w, anchor="w", font=("TkDefaultFont", 9, "bold")).grid(row=0, column=c, padx=2)
        vals = self.cfg_loaded.get(g, {})
        row = 1
        for f in self.ed.groups[g]:
            if f.is_spare and not self.cfg_spare.get():
                continue
            r = {"f": f}
            label = ("▲ " if f.is_limit else "") + f.label
            r["lbl"] = tk.Label(self.cfg_table, text=label, width=34, anchor="w", fg=LIMIT_FG if f.is_limit else "black",
                                font=("TkDefaultFont", 9, "bold" if f.is_limit else "normal"))
            r["var"] = tk.StringVar()
            r["ent"] = tk.Entry(self.cfg_table, textvariable=r["var"], width=14, justify="right")
            r["unit"] = ttk.Label(self.cfg_table, text=f.unit, width=6)
            r["raw"] = ttk.Label(self.cfg_table, text="–", width=12, anchor="e")
            r["desc"] = ttk.Label(self.cfg_table, text="", width=70, anchor="w", wraplength=520, justify="left")
            r["orig"] = None
            if f.path in vals:
                self._cfg_set(r, vals[f.path])
            else:
                r["desc"].config(text=f.desc[:200])
            r["var"].trace_add("write", lambda *a, r=r: self._cfg_mark(r))
            for c, w in enumerate((r["lbl"], r["ent"], r["unit"], r["raw"], r["desc"])):
                w.grid(row=row, column=c, padx=2, pady=1, sticky="w")
            self.cfg_rows.append(r)
            row += 1

    def _cfg_set(self, r: dict, raw: int):
        f: C.CfgField = r["f"]
        r["orig"] = f.to_text(raw)
        r["var"].set(r["orig"])
        r["raw"].config(text=str(raw) if not f.is_hex else f"{raw & 0xFFFFFFFF:#x}")
        extra = C.decode_modes(f.label, raw)
        text = (extra + " – " if extra else "") + (f"⚠ {f.note}. " if f.note else "") + f.desc[:220]
        r["desc"].config(text=text)
        r["ent"].config(bg="white")

    def _cfg_mark(self, r: dict):
        if r.get("orig") is not None:
            r["ent"].config(bg=CHANGED_BG if r["var"].get() != r["orig"] else "white")

    def cfg_read(self, then=None):
        if not self._ensure():
            return
        g = self._cfg_cur_group()
        if not g:
            return
        ed = self.ed

        def ok(vals):
            self.cfg_loaded[g] = vals
            self.cfg_show()
            self.app.status(f"Leste {len(vals)} registre i «{g}»")
            if then:
                then()
        self._job(lambda: ed.read_group(g), ok)

    def cfg_write(self):
        if not self._ensure():
            return
        g = self._cfg_cur_group()
        if not g or g not in self.cfg_loaded:
            messagebox.showinfo("Les først", "Trykk «Les gruppe» før du skriver."); return
        changes: dict[str, int] = {}
        lines, warns = [], []
        for r in self.cfg_rows:
            f: C.CfgField = r["f"]
            if r["orig"] is None or r["var"].get() == r["orig"]:
                continue
            try:
                new = f.parse(r["var"].get())
            except ValueError as e:
                messagebox.showerror("Ugyldig verdi", f"{f.label}: {e}"); return
            old = self.cfg_loaded[g][f.path]
            if new == old:
                continue
            changes[f.path] = new
            lines.append(f"• {f.label}: {f.to_text(old)} → {f.to_text(new)} {f.unit}".rstrip())
            if f.is_limit and new > old:
                warns.append(f"{f.label} økes – kontroller at den nye grensen er trygg for lasten")
            if f.note:
                warns.append(f"{f.label}: {f.note}")
        if not changes:
            messagebox.showinfo("Ingen endringer", "Ingen felt er endret."); return
        ed = self.ed
        snapshot = dict(self.cfg_loaded[g])

        def go(outputs_on: bool):
            w = list(warns)
            if outputs_on:
                w.insert(0, "Effekttrinnene er PÅ (MainOnOff ≠ 0). Endringen får FPGA-en til å reinitialiseres.")
            msg = f"Skrive {len(changes)} endring(er) i «{g}»?\n\n" + "\n".join(lines)
            if w:
                msg += "\n\nADVARSLER:\n" + "\n".join("⚠ " + x for x in w) + "\n\nSkrive likevel?"
            if not messagebox.askyesno("Bekreft skriving", msg, icon="warning" if w else "question", default="no"):
                return
            try:
                path = C.save_backup(f"config_{g.replace(' ', '')}", {p: v for p, v in snapshot.items()})
                self.app.logline(f"Konfigurasjons-sikkerhetskopi: {path}")
            except OSError as e:
                if not messagebox.askyesno("Sikkerhetskopi feilet", f"{e}\n\nSkrive uten sikkerhetskopi?", default="no"):
                    return

            def ok(vals):
                self.cfg_loaded[g] = vals
                self.cfg_show()
                self.app.status(f"Skrev {len(changes)} felt i «{g}» og leste tilbake")
            self._job(lambda: ed.write_group(g, changes), ok)
        self._job(ed.outputs_on, go)
