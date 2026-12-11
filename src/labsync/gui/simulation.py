"""Simulation mode in the desktop app: the banner, the guarded switch and the test-data generator."""

from __future__ import annotations

import logging
import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox, ttk
from typing import Any

from .. import simulation
from ..devices.catalog import PROFILES, find_profile
from . import theme
from .common import PAD, center_on, scroll_tab
from .dialogs import _Dialog

log = logging.getLogger("labsync.gui")

# Simulation is always shown in this colour, in light and dark themes alike
BANNER_BG = "#B45309"
BANNER_FG = "#FFFFFF"


def title_for(app_name: str, simulating: bool) -> str:
    return f"{app_name} - SIMULATION (test data only)" if simulating else app_name


class Banner(tk.Frame):
    """The strip across the top of the window while simulating. It can't be hidden or closed."""

    def __init__(self, parent: tk.Misc, on_generate: Callable[[], None], on_leave: Callable[[], None]):
        super().__init__(parent, background=BANNER_BG, padx=PAD * 2, pady=PAD)
        font = theme.FONTS.get("body", ("TkDefaultFont", 10))
        bold = (font[0], font[1], "bold") if isinstance(font, tuple) and len(font) >= 2 else "TkDefaultFont"
        tk.Label(self, text="SIMULATION", background=BANNER_FG, foreground=BANNER_BG, font=bold,
                 padx=PAD, pady=2).pack(side="left", padx=(0, PAD))
        since = simulation.started_at_text()
        tk.Label(self, text=simulation.banner_text() + (f" On since {since}." if since else ""),
                 background=BANNER_BG, foreground=BANNER_FG, font=font, anchor="w", justify="left",
                 wraplength=theme.px(820)).pack(side="left", fill="x", expand=True)
        for text, cmd in (("Turn off simulation…", on_leave), ("Make test data…", on_generate)):
            tk.Button(self, text=text, command=cmd, background=BANNER_FG, foreground=BANNER_BG,
                      activebackground="#FDE68A", relief="flat", padx=PAD, pady=2, font=bold,
                      cursor="hand2").pack(side="right", padx=(PAD, 0))


class ConfirmSimulation(_Dialog):
    """Turning simulation on needs the word typed out, so it can't happen by a stray click."""

    def __init__(self, parent: tk.Misc):
        super().__init__(parent, "Turn on simulation mode")
        body = self.body
        text = (
            "Simulation mode is for testing the connection to Serenity (or any destination) with made-up "
            "results and images.\n\n"
            "While it is on:\n"
            "  •  Analyzers and imaging devices are NOT received. Instruments keep their results until "
            "LabSync is back in normal mode, as they do when this computer is off.\n"
            "  •  LabSync uses a separate copy of its settings and a separate database. Real results are not "
            "shown, changed or sent.\n"
            "  •  Everything sent is marked as simulated, and sample IDs start with SIM-.\n\n"
            "When you turn it off, nothing made during simulation is sent again: it stays in the simulation "
            "folder.\n\nLabSync restarts to switch.")
        ttk.Label(body, text=text, wraplength=theme.px(520), justify="left").pack(anchor="w")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(PAD * 1.5, 0))
        ttk.Label(row, text=f"Type {simulation.CONFIRM_WORD} to confirm").pack(side="left", padx=(0, PAD))
        self.v_word = tk.StringVar()
        entry = ttk.Entry(row, textvariable=self.v_word, width=16)
        entry.pack(side="left")
        self.finish_layout("Restart in simulation mode")
        entry.focus_set()

    def collect(self) -> bool:
        if self.v_word.get().strip() != simulation.CONFIRM_WORD:
            raise ValueError(f"Type {simulation.CONFIRM_WORD} (in capitals) to turn on simulation mode.")
        return True


def confirm_leave(parent: tk.Misc) -> bool:
    return messagebox.askyesno(
        "Turn off simulation mode",
        "LabSync will restart with its real settings and data, and start receiving analyzers again.\n\n"
        "Simulated results and images stay in the simulation folder. They are not moved into the real "
        "data and are never sent again.\n\nTurn off simulation mode now?",
        icon="warning", parent=parent)


class SimulationDialog(_Dialog):
    """Make simulated results for an instrument, or a simulated imaging study, and send them through
    the normal delivery path. Stays open so several runs can be made in a row."""

    def __init__(self, parent: tk.Misc, devices: list[dict[str, Any]], imaging_on: bool,
                 on_lab: Callable[[dict[str, Any], int, list[str], str, float], None],
                 on_images: Callable[[str, int, str, str], None]):
        super().__init__(parent, "Make test data (simulation)")
        self.on_lab, self.on_images = on_lab, on_images
        self.choices: dict[str, dict[str, Any]] = {}
        for d in devices:
            p = find_profile(d.get("profile", ""))
            self.choices[f"{d.get('name') or d.get('id')} ({p.label if p else d.get('profile')})"] = d
        for p in PROFILES:
            self.choices.setdefault(f"Any {p.label} [{p.category}]",
                                    {"id": f"sim-{p.id}", "name": f"Simulated {p.label}", "profile": p.id,
                                     "_simulated_only": True})

        nb = ttk.Notebook(self.body)
        nb.pack(fill="both", expand=True)
        f = scroll_tab(nb, "Lab results", padding=PAD * 1.5)
        names = list(self.choices)
        self.v_dev = tk.StringVar(value=names[0] if names else "")
        f.add("Instrument", ttk.Combobox(f, textvariable=self.v_dev, values=names, state="readonly", width=56),
              hint="Your instruments first, then every supported model. The message is built in that instrument's "
                   "protocol (ASTM, HL7 or POCT1-A) and read by LabSync's own parser.")
        self.v_count = tk.StringVar(value="1")
        f.add("Samples", ttk.Spinbox(f, from_=1, to=200, textvariable=self.v_count, width=6))
        self.v_samples = tk.StringVar()
        f.add("Sample IDs", ttk.Entry(f, textvariable=self.v_samples),
              hint="Optional, comma separated: use the barcodes of test orders to see results land on them. "
                   "Left empty, IDs like SIM-123456 are made up.")
        self.v_patient = tk.StringVar()
        f.add("Patient ID", ttk.Entry(f, textvariable=self.v_patient), hint="Optional. Made up (SIM-P…) if empty.")
        self.v_abn = tk.StringVar(value="20")
        f.add("Abnormal %", ttk.Spinbox(f, from_=0, to=100, increment=10, textvariable=self.v_abn, width=6))
        ttk.Button(f, text="Send lab results", style="Accent.TButton", command=self._lab).grid(
            row=f._row, column=1, sticky="w", pady=(PAD, 0))

        g = scroll_tab(nb, "Imaging", padding=PAD * 1.5)
        if not imaging_on:
            g.add("", ttk.Label(g, style="Hint.TLabel", wraplength=theme.px(460), justify="left",
                                text="The imaging module is off. Turn it on, with Serenity (or another destination) "
                                     "under Imaging settings, to send simulated images. No DICOM port is opened "
                                     "while simulating."))
        labels = {f"{label} ({code})": code for code, (_, label) in simulation.MODALITIES.items()}
        self.modalities = labels
        self.v_mod = tk.StringVar(value=next(iter(labels)))
        g.add("Modality", ttk.Combobox(g, textvariable=self.v_mod, values=list(labels), state="readonly", width=24))
        self.v_images = tk.StringVar(value="3")
        g.add("Images", ttk.Spinbox(g, from_=1, to=50, textvariable=self.v_images, width=6))
        self.v_acc = tk.StringVar()
        g.add("Accession number", ttk.Entry(g, textvariable=self.v_acc),
              hint="Optional: a test order's accession number. Made up (SIM-A…) if empty.")
        self.v_ipat = tk.StringVar()
        g.add("Patient ID", ttk.Entry(g, textvariable=self.v_ipat))
        b = ttk.Button(g, text="Send images", style="Accent.TButton", command=self._images)
        b.grid(row=g._row, column=1, sticky="w", pady=(PAD, 0))
        if not imaging_on:
            b.state(["disabled"])

        self.l_status = ttk.Label(self.body, text="", style="Hint.TLabel", wraplength=theme.px(560), justify="left")
        self.l_status.pack(side="bottom", anchor="w", pady=(PAD, 0), before=nb)  # stays in view
        # Not a form to save: only Close, and it stays open for several runs
        ttk.Button(self.buttons, text="Close", command=self.destroy).pack(side="right")
        self.configure(background=theme.color("bg"))
        center_on(self, self.master)
        theme.window_chrome(self)
        self.scrim.keep_below(self)
        self.grab_set()

    def _int(self, var: tk.StringVar, lo: int, hi: int, what: str) -> int:
        try:
            n = int(float(var.get()))
        except ValueError:
            raise ValueError(f"{what} must be a number") from None
        if not lo <= n <= hi:
            raise ValueError(f"{what} must be between {lo} and {hi}")
        return n

    def status(self, text: str) -> None:
        if self.winfo_exists():
            self.l_status.configure(text=text)

    def _lab(self) -> None:
        try:
            dev = self.choices[self.v_dev.get()]
            count = self._int(self.v_count, 1, 200, "Samples")
            abnormal = self._int(self.v_abn, 0, 100, "Abnormal %") / 100
        except (KeyError, ValueError) as exc:
            messagebox.showerror("Check the form", str(exc), parent=self)
            return
        samples = [s.strip() for s in self.v_samples.get().split(",") if s.strip()]
        self.status("Sending…")
        self.on_lab(dev, count, samples, self.v_patient.get().strip(), abnormal)

    def _images(self) -> None:
        try:
            n = self._int(self.v_images, 1, 50, "Images")
        except ValueError as exc:
            messagebox.showerror("Check the form", str(exc), parent=self)
            return
        self.status("Sending…")
        self.on_images(self.modalities[self.v_mod.get()], n, self.v_acc.get().strip(), self.v_ipat.get().strip())

    def collect(self) -> bool:
        return True


def tray_icon(source: str, target) -> str:
    """The tray icon with an orange frame and SIM on it, so the mode shows even when the window is hidden."""
    try:
        from PIL import Image, ImageDraw

        img = Image.open(source).convert("RGBA").resize((64, 64))
        draw = ImageDraw.Draw(img)
        draw.rectangle((0, 0, 63, 63), outline=BANNER_BG, width=6)
        draw.rectangle((0, 40, 63, 63), fill=BANNER_BG)
        draw.text((14, 44), "SIM", fill=BANNER_FG)
        img.save(target)
        return str(target)
    except Exception:
        log.info("could not make the simulation tray icon", exc_info=True)
        return source
