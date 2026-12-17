"""LabSync desktop window.

Layout: a sidebar (pages, receiving switch, integrations, theme) and a content
area with status cards along the top and the current page below. Pages are
built once and raised when picked; each refreshes only while it is visible.
"""

from __future__ import annotations

import asyncio
import copy
import csv
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from collections import deque
from datetime import UTC, datetime, timedelta
from tkinter import filedialog, messagebox, ttk
from typing import Any

from .. import __version__, credits, paths, plugins, simulation, sync_status, updater
from ..config import ConfigManager, delivery_notes, new_destination, new_device, validate
from ..devices.catalog import find_profile
from ..engine import Engine
from ..logging_setup import log_feed
from ..storage.db import Database
from ..transport.runner import DeviceStatus
from . import simulation as simview
from . import theme
from .common import PAD, bind_context_menu, copy_text, local_ts, make_tree, one_line, replace_rows
from .correction import CorrectReportDialog
from .device_grid import DeviceGrid
from .dialogs import DestinationDialog, DeviceDialog, ImagingDialog, SettingsDialog
from .tray import Tray
from .viewers import ImagingStudyWindow, RawMessageWindow, ReportWindow

log = logging.getLogger("labsync.gui")

STATE_LABELS = {
    "stopped": "Stopped", "starting": "Starting", "listening": "Waiting for analyzer", "connecting": "Connecting",
    "connected": "Connected", "error": "Error",
}

PAGES = (
    ("Instruments", "instruments", "Analyzers connected to this computer"),
    ("Imaging", "imaging", "Images received from CT, MRI, X-ray and ultrasound devices"),
    ("Results", "results", "Every lab result and imaging study received, and whether it synced"),
    ("Delivery", "delivery", "Where results are sent"),
    ("Messages", "messages", "Every transmission, exactly as it was on the wire"),
    ("Log", "log", "What LabSync is doing right now"),
)

THEME_CYCLE = {"system": "light", "light": "dark", "dark": "system"}


def apply_theme(root: tk.Tk, mode: str) -> None:
    """Kept for callers of the old helper; see ``theme.apply``."""
    theme.apply(root, mode)


IMG_PREFIX = "img:"  # Results row id of an imaging study (lab results use their number)
SHOW_CHOICES = ("Lab and imaging", "Lab results", "Imaging")
STATUS_CHOICES = {"Any status": None, "Needs attention": sync_status.NEEDS_ATTENTION,
                  "Not synced yet": sync_status.NOT_SYNCED, "Synced": (sync_status.SYNCED,)}


def _kind(row: Any) -> str:
    """Type column of Results: lab (patient or QC), corrected in LabSync."""
    parts = ["Lab QC"] if row["is_qc"] else ["Lab"]
    if row["revision"]:
        parts.append("Corrected" if row["revision"] == 1 else f"Corrected ×{row['revision']}")
    return ", ".join(parts)


class MainWindow:
    def __init__(self, root: tk.Tk, mgr: ConfigManager, engine: Engine, db: Database):
        self.root = root
        self.mgr = mgr
        self.engine = engine
        self.db = db
        self.cfg = mgr.snapshot()
        self.statuses: dict[str, DeviceStatus] = {}
        self.quitting = False
        self._dirty = {"results": True, "delivery": True, "messages": True, "imaging": True, "devices": True}
        self._shown = True  # False while minimised or hidden in the tray: nothing is redrawn then
        self._last_imaging = 0.0
        self._last_results = 0.0
        self._last_devices = 0.0
        self._links_sig: object = None
        self._engine_sig: object = None
        self._kpi_text: dict[str, tuple] = {}
        self._log_backlog: deque[tuple[str, str]] = deque(maxlen=4000)
        self.pages: dict[str, ttk.Frame] = {}
        self.nav: dict[str, ttk.Button] = {}
        self.current = "Instruments"
        self._show_requests: queue.SimpleQueue[threading.Event] = queue.SimpleQueue()
        self._quit_requested = threading.Event()
        self.simulating = paths.simulation_active()
        self._sim_dialog: simview.SimulationDialog | None = None
        self._ui_calls: queue.SimpleQueue = queue.SimpleQueue()  # work handed back from the engine thread

        root.title(simview.title_for(self.cfg.get("app_name", "LabSync"), self.simulating))
        # Sized for the screen: 1320x800 at 100 %, larger on high-DPI screens, never more than fits
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{min(theme.px(1320), int(sw * 0.9))}x{min(theme.px(800), int(sh * 0.88))}")
        root.minsize(min(theme.px(1040), int(sw * 0.8)), min(theme.px(640), int(sh * 0.75)))
        icon = paths.resource_path("icon.png")
        try:
            self._icon = tk.PhotoImage(file=str(icon))
            root.iconphoto(True, self._icon)
        except tk.TclError:
            self._icon = None
        if sys.platform == "win32":
            try:
                root.iconbitmap(str(paths.resource_path("icon.ico")))
            except tk.TclError:
                pass

        self._build()
        theme.on_change(self._recolor)
        self._recolor()
        tray_icon, tray_title = str(paths.resource_path("icon.png")), "LabSync"
        if self.simulating:
            tray_icon = simview.tray_icon(tray_icon, paths.simulation_home() / "tray-simulation.png")
            tray_title = "LabSync - SIMULATION (test data only)"
        self.tray = Tray(tray_icon, tray_title, self.show,
                         lambda: self.root.after(0, self.quit))  # menu runs on the tray thread
        if self.simulating:  # also when it starts hidden in the tray at sign-in
            self.root.after(3000, lambda: self.tray.notify(
                "LabSync is in SIMULATION mode: analyzers are not being received.", "LabSync - SIMULATION"))
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        # Windows sign-out, shutdown and the installer's Restart Manager send WM_QUERYENDSESSION,
        # which Tk turns into WM_SAVE_YOURSELF. Quit for real then; closing only hides to the tray.
        root.protocol("WM_SAVE_YOURSELF", lambda: self.root.after(0, self.quit))
        if sys.platform == "darwin":
            root.createcommand("tk::mac::ReopenApplication", self.show)
            root.createcommand("tk::mac::Quit", self.quit)
        self.refresh_devices()
        self.root.after(250, self._poll_events)
        self.root.after(2000, self._periodic)
        if self.cfg.get("check_updates", True):
            self.root.after(15000, lambda: self.check_updates(silent=True))
        if mgr.migrated_from:
            self.root.after(800, lambda: messagebox.showinfo(
                "Settings migrated",
                "Your LabSync 1.x settings were converted. Your analyzer and external server were carried over; "
                "a backup of the old file was kept next to the new configuration.", parent=self.root))

    # ================================================================== layout
    def _build(self) -> None:
        r = self.root
        r.bind_all("<Control-q>", lambda e: self.quit())
        r.bind_all("<Control-comma>", lambda e: self.edit_settings())
        self._menu = tk.Menu(r, tearoff=False)
        self._menu.add_command(label="Settings…", command=self.edit_settings, accelerator="Ctrl+,")
        self._menu.add_command(label="Imaging settings…", command=self.edit_imaging)
        self._menu.add_separator()
        if self.simulating:
            self._menu.add_command(label="Make test data…", command=self.make_test_data)
            self._menu.add_command(label="Turn off simulation mode…", command=self.leave_simulation)
        else:
            self._menu.add_command(label="Simulation mode…", command=self.enter_simulation)
        self._menu.add_separator()
        self._menu.add_command(label="Open data folder", command=lambda: _open_path(paths.data_home()))
        self._menu.add_command(label="Open log folder", command=lambda: _open_path(paths.log_dir()))
        self._menu.add_separator()
        self._menu.add_command(label="Check for updates…", command=lambda: self.check_updates(silent=False))
        self._menu.add_command(label="Documentation",
                               command=lambda: webbrowser.open("https://github.com/harrisyn/LabAnalyzer#readme"))
        self._menu.add_command(label="About LabSync", command=self.about)
        self._menu.add_separator()
        self._menu.add_command(label="Quit", command=self.quit, accelerator="Ctrl+Q")
        if sys.platform == "darwin":  # macOS keeps its menu bar
            menubar = tk.Menu(r)
            menubar.add_cascade(label="LabSync", menu=self._menu)
            r.config(menu=menubar)

        if self.simulating:  # across the whole top, above the sidebar and pages, and never hidden
            self.banner = simview.Banner(r, self.make_test_data, self.leave_simulation)
            self.banner.pack(side="top", fill="x")
        self._build_sidebar()
        main = ttk.Frame(r, padding=(PAD * 3, PAD * 2.5, PAD * 3, PAD))
        main.pack(side="left", fill="both", expand=True)
        self.main = main

        # Status cards
        kpis = ttk.Frame(main)
        kpis.pack(fill="x", pady=(0, PAD))
        self.kpis: dict[str, ttk.Label] = {}
        self.kpi_cards: dict[str, ttk.Frame] = {}
        for i, (key, title) in enumerate((("connected", "Instruments online"), ("today", "Results today"),
                                          ("pending", "Waiting to send"), ("failed", "Failed deliveries"),
                                          ("images", "Images waiting"))):
            card = ttk.Frame(kpis, style="Card.TFrame", padding=theme.CARD_PAD)
            card.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else PAD // 2, 0))
            kpis.columnconfigure(i, weight=1, uniform="kpi")
            self.kpis[key] = ttk.Label(card, text="–", style="CardBig.TLabel")
            self.kpis[key].pack(anchor="w", padx=4)
            ttk.Label(card, text=title, style="CardHint.TLabel").pack(anchor="w", padx=4)
            self.kpi_cards[key] = card

        status = ttk.Frame(main)
        status.pack(fill="x", side="bottom", pady=(PAD // 2, 0))
        self.l_status = ttk.Label(status, text="", style="Hint.TLabel")
        self.l_status.pack(side="left")
        where = f"SIMULATION data: {paths.data_home()}" if self.simulating else str(paths.app_home())
        ttk.Label(status, text=f"LabSync {__version__} · {where}", style="Hint.TLabel").pack(side="right")

        self.content = ttk.Frame(main)
        self.content.pack(fill="both", expand=True, pady=(PAD, 0))
        self.content.rowconfigure(0, weight=1)
        self.content.columnconfigure(0, weight=1)
        self._build_devices()
        self._build_imaging()
        self._build_results()
        self._build_delivery()
        self._build_messages()
        self._build_log()
        self.select_page(self.current)

    def _build_sidebar(self) -> None:
        side = ttk.Frame(self.root, style="Sidebar.TFrame", padding=(PAD * 1.5, PAD * 2.5, PAD * 1.5, PAD * 2))
        side.pack(side="left", fill="y")
        self.sidebar = side
        brand = ttk.Frame(side, style="Sidebar.TFrame")
        brand.pack(fill="x", padx=PAD, pady=(0, PAD * 3))
        self._brand_icon = None
        try:
            from PIL import Image, ImageTk

            img = Image.open(paths.resource_path("icon.png")).convert("RGBA").resize((30, 30), Image.LANCZOS)
            self._brand_icon = ImageTk.PhotoImage(img)
            ttk.Label(brand, image=self._brand_icon, style="Sidebar.TLabel").pack(side="left", padx=(0, PAD))
        except Exception:
            pass
        names = ttk.Frame(brand, style="Sidebar.TFrame")
        names.pack(side="left")
        ttk.Label(names, text=self.cfg.get("app_name", "LabSync"), style="Brand.TLabel").pack(anchor="w")
        self.l_instance = ttk.Label(names, text=self.cfg.get("instance_id", ""), style="SidebarHint.TLabel")
        self.l_instance.pack(anchor="w")

        for title, icon_name, _ in PAGES:
            b = ttk.Button(side, text=f"  {title}", style="Nav.TButton", compound="left", width=20,
                           command=lambda t=title: self.select_page(t), takefocus=False)
            b.pack(fill="x", pady=1)
            b._icon_name = icon_name  # type: ignore[attr-defined]
            self.nav[title] = b

        foot = ttk.Frame(side, style="Sidebar.TFrame")
        foot.pack(side="bottom", fill="x")
        self.side_links = ttk.Frame(foot, style="Sidebar.TFrame")
        self.side_links.pack(fill="x", pady=(0, PAD))
        self.l_receiving = ttk.Label(foot, text="", style="PillNeutral.TLabel")
        self.l_receiving.pack(anchor="w", pady=(0, PAD))
        self.b_engine = ttk.Button(foot, text="Stop receiving", command=self.toggle_engine)
        self.b_engine.pack(fill="x", pady=(0, PAD))
        row = ttk.Frame(foot, style="Sidebar.TFrame")
        row.pack(fill="x")
        self.b_settings = ttk.Button(row, text="  Settings", style="Nav.TButton", compound="left",
                                     command=self.edit_settings, takefocus=False)
        self.b_settings.pack(side="left", fill="x", expand=True)
        self.b_theme = ttk.Button(row, style="Nav.TButton", command=self.cycle_theme, takefocus=False, width=0)
        self.b_theme.pack(side="left", padx=(2, 0))
        self.b_more = ttk.Button(row, style="Nav.TButton", takefocus=False, width=0,
                                 command=lambda: self._menu.tk_popup(self.b_more.winfo_rootx(),
                                                                     self.b_more.winfo_rooty() - 10))
        self.b_more.pack(side="left", padx=(2, 0))

    def _recolor(self) -> None:
        """Things that aren't ttk styles: icons, tag colours, text widgets."""
        for b in self.nav.values():
            name = b._icon_name  # type: ignore[attr-defined]
            b.configure(image=(theme.icon(name, 18, "muted"), "selected", theme.icon(name, 18, "accent")))
        self.b_settings.configure(image=theme.icon("settings", 18, "muted"))
        self.b_theme.configure(image=theme.icon("moon" if theme.mode() == "dark" else "sun", 18, "muted"))
        self.b_more.configure(image=theme.icon("more", 18, "muted"))
        c = theme.color
        self.t_fail_detail.configure(background=c("surface2"), foreground=c("text"), selectbackground=c("accent_soft"),
                                     selectforeground=c("text"), font=theme.FONTS.get("table", ("TkDefaultFont", 10)))
        for tree in (self.t_dev, self.t_img, self.t_res, self.t_dst, self.t_fail, self.t_msg):
            tree.tag_configure("connected", foreground=c("ok"))
            tree.tag_configure("error", foreground=c("danger"))
            tree.tag_configure("problem", foreground=c("danger"))
            tree.tag_configure("failed", foreground=c("danger"))
            tree.tag_configure("abnormal", foreground=c("danger"))
            tree.tag_configure("waiting", foreground=c("warn"))
            tree.tag_configure("warn", foreground=c("warn"))
            tree.tag_configure("disabled", foreground=c("faint"))
            tree.tag_configure("qc", foreground=c("muted"))
            # sync status (sync_status.TAGS): calm when synced, red only when it failed
            tree.tag_configure("synced", foreground=c("ok"))
            tree.tag_configure("sending", foreground=c("text"))
            tree.tag_configure("attention", foreground=c("warn"))
            tree.tag_configure("unrouted", foreground=c("muted"))
        self.t_log.configure(background=c("surface"), foreground=c("text"), insertbackground=c("text"),
                             selectbackground=c("accent_soft"), font=theme.FONTS.get("mono", ("TkFixedFont", 9)))
        self.t_log.tag_configure("WARNING", foreground=c("warn"))
        self.t_log.tag_configure("ERROR", foreground=c("danger"))
        self.t_log.tag_configure("CRITICAL", foreground=c("danger"))
        self.t_log.tag_configure("DEBUG", foreground=c("muted"))
        self._update_engine_button()

    def _page(self, title: str, subtitle: str) -> tuple[ttk.Frame, ttk.Frame]:
        """A page: title and actions on top, then a card for the content. Returns (actions, card)."""
        page = ttk.Frame(self.content)
        page.grid(row=0, column=0, sticky="nsew")
        head = ttk.Frame(page)
        head.pack(fill="x", pady=(0, PAD))
        left = ttk.Frame(head)
        left.pack(side="left")
        ttk.Label(left, text=f"{title} (simulated)" if self.simulating else title, style="Title.TLabel").pack(anchor="w")
        ttk.Label(left, text=f"Test data only · {subtitle}" if self.simulating else subtitle,
                  style="Subtitle.TLabel").pack(anchor="w")
        actions = ttk.Frame(head)
        actions.pack(side="right", anchor="s")
        card = ttk.Frame(page, style="Card.TFrame", padding=theme.CARD_PAD)
        card.pack(fill="both", expand=True)
        self.pages[title] = page
        return actions, card

    def _actions(self, parent: tk.Misc, buttons: list[tuple[str, Any]]) -> None:
        for text, cmd in buttons:
            if text == "|":
                ttk.Separator(parent, orient="vertical").pack(side="left", fill="y", padx=PAD // 2, pady=4)
            else:
                primary = text.startswith("Add") or text.endswith("settings…")
                ttk.Button(parent, text=text, command=cmd, style="Accent.TButton" if primary else "TButton"
                           ).pack(side="left", padx=(4, 0))

    def _holder(self, card: ttk.Frame) -> ttk.Frame:
        holder = ttk.Frame(card, style="Inner.TFrame")
        holder.pack(fill="both", expand=True)
        return holder

    def select_page(self, title: str) -> None:
        self.current = title
        self.pages[title].tkraise()
        for t, b in self.nav.items():
            b.state(["selected"] if t == title else ["!selected"])
        self._refresh_current()

    def cycle_theme(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["theme"] = THEME_CYCLE.get(cfg.get("theme", "system"), "system")
        try:
            self.mgr.save(cfg)
        except OSError:
            pass
        self.cfg = self.mgr.snapshot()
        theme.apply(self.root, self.cfg["theme"])
        self.l_status.configure(text=f"Appearance: {self.cfg['theme']}")

    def _build_devices(self) -> None:
        actions, card = self._page("Instruments", PAGES[0][2])
        self.b_view = ttk.Button(actions, command=self.toggle_device_view, takefocus=False)
        self.b_view.pack(side="left", padx=(4, 0))
        ttk.Separator(actions, orient="vertical").pack(side="left", fill="y", padx=PAD // 2, pady=4)
        self._actions(actions, [("Add instrument", self.add_device), ("Edit", self.edit_device),
                                ("Remove", self.remove_device)])
        # Each card has its own Pause and Reconnect, so these two only show in the list view
        self.dev_list_actions = ttk.Frame(actions)
        self._actions(self.dev_list_actions, [("|", None), ("Enable / disable", self.toggle_device),
                                              ("Reconnect", self.restart_device)])
        self.dev_card = card
        self.grid_view = DeviceGrid(
            self.pages["Instruments"], on_select=self._select_device, on_edit=self.edit_device,
            on_toggle=self.toggle_device, on_reconnect=self.restart_device, on_results=self.show_device_results,
            on_imaging_settings=self.edit_imaging, on_open_imaging=lambda: self.select_page("Imaging"),
            empty_text="No instruments yet. Click 'Add instrument', pick the analyzer model and how it is "
                       "connected (network or serial).")
        holder = self._holder(card)
        self.t_dev = make_tree(holder, [
            ("name", "Name", 220), ("model", "Instrument", 220), ("protocol", "Protocol", 80), ("link", "Link", 170),
            ("state", "Status", 150), ("peer", "Connected from / detail", 200), ("last", "Last message", 140),
            ("msgs", "Messages", 80), ("errors", "Errors", 60)], selectmode="browse")
        self.t_dev.bind("<Double-1>", lambda e: self.edit_device())
        self.t_dev.bind("<<TreeviewSelect>>", lambda e: self.grid_view.select(self._selected(self.t_dev)))
        self._apply_device_view()
        self.l_empty_dev = ttk.Label(card, style="CardHint.TLabel",
                                     text="No instruments yet. Click 'Add instrument', pick the analyzer model and how it is "
                                          "connected (network or serial).")

    def _build_imaging(self) -> None:
        actions, card = self._page("Imaging", PAGES[1][2])
        self._actions(actions, [("Retry selected study", self.retry_imaging_selected),
                                ("Retry all waiting", lambda: self.retry_imaging(None)), ("|", None),
                                ("Imaging settings…", self.edit_imaging)])
        head = ttk.Frame(card, style="Inner.TFrame")
        head.pack(fill="x", pady=(0, PAD), padx=4)
        self.l_img_state = ttk.Label(head, text="", style="CardPillNeutral.TLabel")
        self.l_img_state.pack(anchor="w")
        self.l_img_queue = ttk.Label(head, text="", style="CardHint.TLabel", wraplength=1000, justify="left")
        self.l_img_queue.pack(anchor="w", pady=(6, 0))
        holder = self._holder(card)
        self.t_img = make_tree(holder, [
            ("status", "Sync status", 150, 0), ("time", "Received", 160), ("patient", "Patient", 180),
            ("pid", "Patient ID", 110), ("accession", "Accession", 110), ("modality", "Modality", 70),
            ("desc", "Study", 180), ("sdate", "Study date", 130), ("from", "From", 110), ("images", "Images", 60),
            ("delivery", "Delivery", 260), ("problem", "Problem", 320, 900)])
        self.t_img.bind("<Double-1>", lambda e: self.open_imaging_study())
        self.t_img.bind("<Return>", lambda e: self.open_imaging_study())

    def _build_results(self) -> None:
        actions, card = self._page("Results", PAGES[2][2])
        self._actions(actions, [("Open", self.open_report), ("Correct…", self.correct_report),
                                ("Export CSV…", self.export_results), ("|", None),
                                ("Clear synced…", self.clear_synced)])
        bar = ttk.Frame(card, style="Inner.TFrame")
        bar.pack(fill="x", pady=(0, PAD), padx=4)
        self.v_search = tk.StringVar()
        e = ttk.Entry(bar, textvariable=self.v_search, width=30)
        e.pack(side="left")
        e.insert(0, "")
        e.bind("<Return>", lambda ev: self.refresh_results())
        ttk.Label(bar, text="Search specimen, patient… then Enter", style="CardHint.TLabel").pack(side="left",
                                                                                               padx=(6, PAD * 2))
        self.v_rdev = tk.StringVar(value="All")
        self.cb_rdev = ttk.Combobox(bar, textvariable=self.v_rdev, state="readonly", width=22)
        self.cb_rdev.pack(side="left", padx=4)
        self.cb_rdev.bind("<<ComboboxSelected>>", lambda ev: self.refresh_results())
        self.v_period = tk.StringVar(value="Last 7 days")
        cb = ttk.Combobox(bar, textvariable=self.v_period, state="readonly", width=12,
                          values=["Today", "Last 7 days", "Last 30 days", "All"])
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda ev: self.refresh_results())
        self.v_hideqc = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="Hide QC", variable=self.v_hideqc, command=self.refresh_results,
                        style="Card.TCheckbutton").pack(side="left", padx=PAD)
        ttk.Button(bar, text="Refresh", command=self.refresh_results).pack(side="right")
        bar2 = ttk.Frame(card, style="Inner.TFrame")
        bar2.pack(fill="x", pady=(0, PAD), padx=4)
        ttk.Label(bar2, text="Show", style="Card.TLabel").pack(side="left")
        self.v_rshow = tk.StringVar(value=SHOW_CHOICES[0])
        cb = ttk.Combobox(bar2, textvariable=self.v_rshow, state="readonly", width=16, values=list(SHOW_CHOICES))
        cb.pack(side="left", padx=(6, PAD))
        cb.bind("<<ComboboxSelected>>", lambda ev: self.refresh_results())
        ttk.Label(bar2, text="Status", style="Card.TLabel").pack(side="left")
        self.v_rstatus = tk.StringVar(value="Any status")
        cb = ttk.Combobox(bar2, textvariable=self.v_rstatus, state="readonly", width=16, values=list(STATUS_CHOICES))
        cb.pack(side="left", padx=(6, PAD * 2))
        cb.bind("<<ComboboxSelected>>", lambda ev: self.refresh_results())
        # At a glance: how many of the rows listed synced, are on their way, or need someone
        self.l_rsummary = ttk.Label(bar2, text="", style="CardHint.TLabel")
        self.l_rsummary.pack(side="left")
        holder = self._holder(card)
        self.t_res = make_tree(holder, [
            ("status", "Sync status", 165, 0), ("time", "Received", 150, 0), ("device", "Instrument / device", 170, 60),
            ("kind", "Type", 90), ("specimen", "Specimen / accession", 130), ("pid", "Patient ID", 110),
            ("pname", "Patient", 170, 80), ("tests", "Tests / images", 100), ("abn", "Abnormal", 70),
            ("problem", "Problem", 260, 700)])
        self.t_res.bind("<Double-1>", lambda e: self.open_report())
        self.t_res.bind("<Return>", lambda e: self.open_report())
        bind_context_menu(self.t_res, self._results_menu)

    def _build_delivery(self) -> None:
        actions, card = self._page("Delivery", PAGES[3][2])
        self._actions(actions, [("Test", self.test_selected_destination), ("Send now", self.flush_destination),
                                ("Retry failed", self.retry_failed), ("|", None), ("Edit", self.edit_destination),
                                ("Remove", self.remove_destination), ("Add destination", self.add_destination)])
        top = self._holder(card)
        self.t_dst = make_tree(top, [
            ("name", "Destination", 200, 60), ("type", "Type", 90), ("target", "Target", 240, 300), ("sched", "Schedule", 120),
            ("pending", "Waiting", 70), ("sent", "Sent", 70), ("failed", "Failed", 70), ("last", "Last error", 320, 900)],
            height=6, selectmode="browse")
        self.t_dst.bind("<Double-1>", lambda e: self.edit_destination())
        bind_context_menu(self.t_dst, self._destination_menu)
        page = self.pages["Delivery"]
        card.pack_configure(expand=False)
        head = ttk.Frame(page)
        head.pack(fill="x", pady=(PAD * 2, PAD))
        ttk.Label(head, text="Failed deliveries", style="Section.TLabel").pack(side="left")
        ttk.Label(head, text="not retried automatically", style="Hint.TLabel").pack(side="left", padx=PAD)
        ttk.Button(head, text="Retry selected", command=self.retry_selected).pack(side="right")
        card2 = ttk.Frame(page, style="Card.TFrame", padding=theme.CARD_PAD)
        card2.pack(fill="both", expand=True)
        holder2 = self._holder(card2)
        self.t_fail = make_tree(holder2, [
            ("time", "Last attempt", 150, 0), ("dest", "Destination", 160, 40), ("specimen", "Specimen", 120),
            ("device", "Instrument", 220, 80), ("attempts", "Attempts", 70), ("code", "Code", 60),
            ("error", "Error", 420, 1000)], height=8)
        bind_context_menu(self.t_fail, self._failed_menu)
        # The full error of the selected failure, readable and copyable without opening anything
        self.t_fail_detail = tk.Text(holder2, height=3, wrap="word", borderwidth=0, highlightthickness=0,
                                     padx=8, pady=6, cursor="arrow")
        self.t_fail_detail.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(PAD // 2, 0))
        self.t_fail.bind("<<TreeviewSelect>>", lambda e: self._show_failure(), add="+")
        self._show_failure()

    def _build_messages(self) -> None:
        actions, card = self._page("Messages", PAGES[4][2])
        self._actions(actions, [("View", self.open_message), ("Refresh", self.refresh_messages)])
        holder = self._holder(card)
        self.t_msg = make_tree(holder, [
            ("time", "Time", 150), ("device", "Instrument", 170), ("dir", "Dir", 45), ("protocol", "Protocol", 80),
            ("type", "Type", 80), ("sender", "Sender", 200), ("size", "Bytes", 70), ("reports", "Reports", 60),
            ("warn", "Warnings", 300, 900)])
        self.t_msg.bind("<Double-1>", lambda e: self.open_message())

    def _build_log(self) -> None:
        actions, card = self._page("Log", PAGES[5][2])
        self.v_loglevel = tk.StringVar(value="INFO")
        ttk.Label(actions, text="Show").pack(side="left", padx=(0, 4))
        ttk.Combobox(actions, textvariable=self.v_loglevel, values=["DEBUG", "INFO", "WARNING", "ERROR"],
                     state="readonly", width=10).pack(side="left")
        self.v_follow = tk.BooleanVar(value=True)
        ttk.Checkbutton(actions, text="Follow", variable=self.v_follow).pack(side="left", padx=PAD)
        self._actions(actions, [("Clear", lambda: self.t_log.delete("1.0", "end")),
                                ("Open log folder", lambda: _open_path(paths.log_dir()))])
        frame = self._holder(card)
        self.t_log = tk.Text(frame, wrap="none", height=20, borderwidth=0, highlightthickness=0, padx=6, pady=4)
        ys = ttk.Scrollbar(frame, orient="vertical", command=self.t_log.yview)
        self.t_log.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        self.t_log.pack(fill="both", expand=True)

    # ================================================================== refresh
    def _poll_events(self) -> None:
        if self.quitting:
            return
        if self._quit_requested.is_set():  # the installer is about to replace our files
            log.info("quitting at another process's request (installer or labsync quit)")
            self.quit()
            return
        while True:  # LabSync was launched again: come to the front
            try:
                done = self._show_requests.get_nowait()
            except queue.Empty:
                break
            try:
                self._bring_to_front()
            except tk.TclError:
                log.exception("could not show the window")
            else:
                done.set()
        while True:
            try:
                call = self._ui_calls.get_nowait()
            except queue.Empty:
                break
            try:
                call()
            except Exception:
                log.exception("window update failed")
        changed_devices = False
        try:
            for _ in range(500):
                kind, data = self.engine.events.get_nowait()
                if kind == "device":
                    self.statuses[data.device_id] = data
                    changed_devices = True
                elif kind == "message":
                    self._dirty["results"] = self._dirty["messages"] = True
                    self._dirty["delivery"] = True
                elif kind == "delivery":
                    self._dirty["delivery"] = True
                    self._dirty["results"] = True
                elif kind == "engine":
                    self._update_engine_button()
                elif kind == "plugin":
                    self._update_links()
                    self._dirty["imaging"] = self._dirty["devices"] = True
                elif kind == "imaging":
                    self._dirty["imaging"] = self._dirty["devices"] = self._dirty["results"] = True
                elif kind in ("alert", "error"):
                    # Problems nobody would otherwise see until they open the right page.
                    self.tray.notify(str(data))
                    self._dirty["delivery"] = True
        except Exception:
            pass
        shown = self._is_shown()
        if changed_devices:
            self._dirty["devices"] = True
        if shown and not self._shown:
            self._on_restored()
        self._shown = shown
        if shown and self._dirty["devices"]:
            self.refresh_devices()
        self._drain_log(shown)
        if not self.quitting:
            # While hidden only the engine's queues are emptied, less often
            self.root.after(250 if shown else 1000, self._poll_events)

    def _is_shown(self) -> bool:
        try:
            return self.root.state() not in ("withdrawn", "iconic")
        except tk.TclError:
            return False

    def _on_restored(self) -> None:
        """Back from the tray or the taskbar: catch up once with what changed while hidden."""
        self._flush_log_backlog()
        self.root.after_idle(self._catch_up)

    def _catch_up(self) -> None:
        if self.quitting:
            return
        try:
            self._update_kpis()
            self._dirty["imaging"] = True
            self._refresh_current()
        except Exception:
            log.exception("GUI refresh failed")

    def _periodic(self) -> None:
        # Shutting down closes the database; a timer already queued must not read it.
        if self.quitting:
            return
        if self._is_shown():
            try:
                self._update_kpis()
                self._refresh_current()
            except Exception:
                log.exception("GUI refresh failed")
        if not self.quitting:
            self.root.after(2000, self._periodic)

    def _refresh_current(self) -> None:
        tab = self.current
        if tab == "Results" and (self._dirty["results"] or (
                self.engine.imaging_on and time.monotonic() - self._last_results > 10)):
            # imaging deliveries finish without an event, so the studies' status is re-read now and then
            self.refresh_results()
        elif tab == "Delivery" and self._dirty["delivery"]:
            self.refresh_delivery()
        elif tab == "Messages" and self._dirty["messages"]:
            self.refresh_messages()
        elif tab == "Imaging" and (self._dirty["imaging"] or time.monotonic() - self._last_imaging > 10):
            # queue states also change on their own (retries, holds), so refresh now and then anyway
            self.refresh_imaging()
        elif tab == "Instruments" and (self._dirty["devices"] or (
                (self.cfg.get("imaging") or {}).get("enabled") and time.monotonic() - self._last_devices > 5)):
            self.refresh_devices()  # the imaging card's "sending now" changes without an event

    def _drain_log(self, shown: bool = True) -> None:
        feed = log_feed()
        if feed is None:
            return
        levels = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}
        minimum = levels.get(self.v_loglevel.get(), 20)
        batch: list[str] = []
        for _ in range(300 if shown else 5000):
            try:
                rec = feed.queue.get_nowait()
            except Exception:
                break
            if rec.levelno < minimum:
                continue
            line = feed.format(rec) + "\n"
            if shown:
                batch += [line, rec.levelname]
            else:
                # Hidden: keep the newest lines in memory (bounded) and show them on restore
                self._log_backlog.append((line, rec.levelname))
        if batch:
            self._append_log(batch)

    def _flush_log_backlog(self) -> None:
        if self._log_backlog:
            batch = [x for pair in self._log_backlog for x in pair]
            self._log_backlog.clear()
            self._append_log(batch)

    def _append_log(self, batch: list[str]) -> None:
        """``batch`` is text, tag, text, tag…: one Tk call however many lines."""
        self.t_log.insert("end", *batch)
        lines = int(self.t_log.index("end-1c").split(".")[0])
        if lines > 5000:
            self.t_log.delete("1.0", f"{lines - 4000}.0")
        if self.v_follow.get():
            self.t_log.see("end")

    def _update_engine_button(self, force: bool = False) -> None:
        running = self.engine.running
        sig = (running, theme.mode())
        if sig != self._engine_sig or force:
            self._engine_sig = sig
            self._set_engine_button(running)
        self._update_links()

    def _set_engine_button(self, running: bool) -> None:
        self.b_engine.configure(text="Stop receiving" if running else "Start receiving",
                                style="TButton" if running else "Accent.TButton")
        self.l_receiving.configure(text="●  Receiving" if running else "●  Stopped",
                                   style="PillOk.TLabel" if running else "PillWarn.TLabel")

    def _update_links(self) -> None:
        """One chip per enabled integration in the sidebar; nothing when none is on.
        Rebuilt only when something on them changed (this runs every couple of seconds)."""
        states = sorted(self.engine.link_states().items())
        sig = [(pid, name, st.ok, st.text) for pid, (name, st) in states]
        if sig == self._links_sig:
            return
        self._links_sig = sig
        for w in self.side_links.winfo_children():
            w.destroy()
        for _pid, (name, st) in states:
            if st.ok:
                style, text = "PillOk.TLabel", f"{name}: {st.text or 'connected'}"
            elif st.ok is False:
                style, text = "PillDanger.TLabel", f"{name}: offline"
            else:
                style, text = "PillNeutral.TLabel", f"{name}: {st.text or 'checking…'}"
            chip = ttk.Label(self.side_links, text=text, style=style, wraplength=190)
            chip.pack(anchor="w", pady=(0, 4))
            if st.ok is False and st.text:
                ttk.Label(self.side_links, text=st.text, style="SidebarHint.TLabel", wraplength=190,
                          justify="left").pack(anchor="w", pady=(0, 4))

    def _kpi(self, key: str, text: str, **kw: Any) -> None:
        value = (text, tuple(sorted(kw.items())))
        if self._kpi_text.get(key) != value:
            self._kpi_text[key] = value
            self.kpis[key].configure(text=text, **kw)

    def _update_kpis(self) -> None:
        devices = [d for d in self.cfg.get("devices", []) if d.get("enabled", True)]
        online = sum(1 for d in devices if self.statuses.get(d["id"], DeviceStatus(d["id"])).state == "connected")
        self._kpi("connected", f"{online}/{len(devices)}")
        self._kpi("today", str(self.db.counts_today()["results"]))
        stats = self.db.outbox_stats()
        known = {d["id"] for d in self.cfg.get("destinations", [])}
        pending = sum(v.get("pending", 0) for k, v in stats.items() if k in known)
        failed = sum(v.get("failed", 0) for k, v in stats.items() if k in known)
        self._kpi("pending", str(pending))
        self._kpi("failed", str(failed), foreground=theme.color("danger") if failed else theme.color("text"))
        status = self.engine.imaging_status() if (self.cfg.get("imaging") or {}).get("enabled") else None
        if status is not None:
            totals = status["counts"]["totals"]
            self._kpi("images", str(totals["pending"] + totals["sending"] + totals["held"]))
        else:
            self._kpi("images", "off")
        self._update_engine_button()

    def _device_view(self) -> str:
        return "list" if self.cfg.get("instruments_view") == "list" else "grid"

    def _apply_device_view(self) -> None:
        grid = self._device_view() == "grid"
        if grid:
            self.dev_card.pack_forget()
            self.dev_list_actions.pack_forget()
            self.grid_view.pack(fill="both", expand=True)
        else:
            self.grid_view.pack_forget()
            self.dev_card.pack(fill="both", expand=True)
            self.dev_list_actions.pack(side="left")
        self.b_view.configure(text="List view" if grid else "Grid view")

    def toggle_device_view(self) -> None:
        cfg = copy.deepcopy(self.cfg)
        cfg["instruments_view"] = "list" if self._device_view() == "grid" else "grid"
        try:
            self.mgr.save(cfg)
        except OSError:
            pass
        self.cfg = self.mgr.snapshot()
        self._apply_device_view()
        self.refresh_devices()

    def _select_device(self, key: str) -> None:
        if self.t_dev.exists(key):
            self.t_dev.selection_set(key)
            self.t_dev.see(key)

    def show_device_results(self, device_id: str) -> None:
        """Results page, filtered to this instrument."""
        self.v_rdev.set(self._device_name(device_id))
        self.select_page("Results")
        self.refresh_results()

    def _device_tiles(self) -> list:
        from .device_grid import Tile

        tiles = []
        for d in self.cfg.get("devices", []):
            p = find_profile(d.get("profile", ""))
            t = d.get("transport") or {}
            st = self.statuses.get(d["id"])
            enabled = d.get("enabled", True)
            kind = t.get("type", "tcp_server")
            if kind == "serial":
                endpoint = f"Serial port {t.get('port')}"
                hint = f"{t.get('baudrate', 9600)} baud"
                peers_title, empty = "Connected device", "Port not open"
            elif kind == "tcp_client":
                endpoint = f"Connects to {t.get('host')}:{t.get('port')}"
                hint = "LabSync dials the analyzer"
                peers_title, empty = "Connected to", "Not connected"
            else:
                endpoint = f"Listening on port {t.get('port')}"
                host = t.get("host") or "0.0.0.0"
                hint = "All network adapters" if host in ("0.0.0.0", "::", "") else f"Address {host}"
                allowed = [a for a in t.get("allowed_peers") or [] if str(a).strip()]
                if allowed:
                    hint += f" · only {', '.join(allowed[:3])}" + ("…" if len(allowed) > 3 else "")
                peers_title, empty = "Connected devices", "No analyzer connected"
            state = st.state if st else "stopped"
            if self.simulating:
                endpoint, hint = "Simulated: no port or cable is opened", "Use Make test data… for results"
                empty = "Real analyzers are not received while simulating"
            if not enabled:
                label, tone = "Paused", "neutral"
            elif self.simulating:
                label, tone = "Simulated", "warn"
            else:
                label = STATE_LABELS.get(state, state)
                tone = {"connected": "ok", "error": "danger", "listening": "neutral", "connecting": "warn",
                        "starting": "neutral"}.get(state, "warn")
            peers = list(st.peers) if st and enabled else []
            if kind == "serial" and st and state == "connected" and not peers:
                peers = [str(t.get("port"))]
            stats = []
            if st and st.last_message_at:
                stats += [f"Last message {local_ts(st.last_message_at, with_seconds=False)}",
                          f"{st.messages:,} since start"]
            elif enabled:
                stats.append("No messages since start")
            if st and st.errors:
                stats.append(f"{st.errors:,} error(s)")
            protocol = (d.get("options") or {}).get("protocol") or (p.protocol if p else "?")
            tiles.append(Tile(
                key=d["id"], kind="device", title=d.get("name") or d["id"],
                subtitle=f"{p.label if p else d.get('profile')} · {protocol.upper()}", state=label, tone=tone,
                endpoint=endpoint, endpoint_hint=hint, peers_title=peers_title, peers=peers, peers_empty=empty,
                stats=" · ".join(stats), problem=(st.detail if st and state == "error" else ""), enabled=enabled))
        img_cfg = self.cfg.get("imaging") or {}
        if img_cfg.get("enabled"):
            status = self.engine.imaging_status()
            if status is not None:
                if self.simulating and status["running"]:
                    label, tone = "Simulated", "warn"
                elif status["error"]:
                    label, tone = "Error", "danger"
                elif status["running"] and status["listening_on"]:
                    label, tone = ("Receiving", "ok") if status.get("connected") else ("Waiting for images", "neutral")
                else:
                    label, tone = "Stopped", "warn"
                nodes = status["allowed_nodes"]
                peers = [f"{c['ae_title'] or '?'}  {c['ip']}" for c in status.get("connected", [])]
                seen = status.get("seen", [])
                stats = [f"{status['counts']['received_24h']:,} image(s) in 24 h"]
                if seen:
                    stats.append(f"last from {seen[0]['ae_title'] or seen[0]['ip']}")
                hint = f"AE title {img_cfg.get('ae_title')} · " + (
                    "accepts any device" if img_cfg.get("accept_unknown_nodes") else f"{len(nodes)} device(s) allowed")
                tiles.append(Tile(
                    key="__imaging__", kind="imaging", title="Imaging (DICOM)",
                    subtitle="CT, MRI, X-ray and ultrasound devices", state=label, tone=tone,
                    endpoint="Simulated: no DICOM port is opened" if self.simulating
                    else f"Listening on port {img_cfg.get('port')}", endpoint_hint=hint,
                    peers_title="Sending now", peers=peers, peers_empty="No device sending right now",
                    stats=" · ".join(stats), problem=status["error"] or ""))
        return tiles

    def refresh_devices(self) -> None:
        self._dirty["devices"] = False
        self._last_devices = time.monotonic()
        if self._device_view() == "grid":
            self.grid_view.show(self._device_tiles())
        rows = []
        for d in self.cfg.get("devices", []):
            p = find_profile(d.get("profile", ""))
            t = d.get("transport") or {}
            if t.get("type") == "serial":
                link = f"{t.get('port')} @ {t.get('baudrate', 9600)}"
            elif t.get("type") == "tcp_client":
                link = f"→ {t.get('host')}:{t.get('port')}"
            else:
                link = f"listen :{t.get('port')}"
            st = self.statuses.get(d["id"])
            enabled = d.get("enabled", True)
            state = "Disabled" if not enabled else STATE_LABELS.get(st.state, st.state) if st else "Stopped"
            if self.simulating:
                link, state = "simulated (no port)", "Simulated" if enabled else state
            detail = ", ".join(st.peers) if st and st.peers else (st.detail if st else "")
            tags: tuple[str, ...] = ()
            if not enabled:
                tags = ("disabled",)
            elif st and st.state == "connected":
                tags = ("connected",)
            elif st and st.state == "error":
                tags = ("error",)
            protocol = (d.get("options") or {}).get("protocol") or (p.protocol if p else "?")
            rows.append((d["id"], (d.get("name"), p.label if p else d.get("profile"), protocol.upper(), link, state, detail,
                                   local_ts(st.last_message_at) if st else "", st.messages if st else 0,
                                   st.errors if st else 0), tags))
        replace_rows(self.t_dev, rows)
        if rows:
            self.l_empty_dev.pack_forget()
        else:
            self.l_empty_dev.pack(pady=PAD * 3)
        names = ["All"] + [d.get("name", d["id"]) for d in self.cfg.get("devices", [])]
        self.cb_rdev.configure(values=names)

    def _device_name(self, device_id: str) -> str:
        d = next((d for d in self.cfg.get("devices", []) if d["id"] == device_id), None)
        return d.get("name", device_id) if d else device_id

    def refresh_results(self) -> None:
        self._dirty["results"] = False
        self._last_results = time.monotonic()
        device_id = ""
        if self.v_rdev.get() != "All":
            device_id = next((d["id"] for d in self.cfg.get("devices", []) if d.get("name") == self.v_rdev.get()), "")
        since = None
        period = self.v_period.get()
        now = datetime.now().astimezone()
        if period == "Today":
            since = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif period == "Last 7 days":
            since = now - timedelta(days=7)
        elif period == "Last 30 days":
            since = now - timedelta(days=30)
        search = self.v_search.get().strip()
        show = self.v_rshow.get()
        wanted = STATUS_CHOICES.get(self.v_rstatus.get())
        rows: list[tuple[float, tuple[str, tuple, tuple[str, ...]]]] = []
        tally: dict[str, int] = {}

        def add(when: float, iid: str, state: sync_status.SyncState, values: tuple) -> None:
            tally[state.state] = tally.get(state.state, 0) + 1
            if wanted is None or state.state in wanted:
                rows.append((when, (iid, (state.label, *values), (state.tag,))))

        if show != "Imaging":
            for r in self.db.recent_reports(limit=2000, search=search, device_id=device_id,
                                            since=since.astimezone(UTC).isoformat() if since else None,
                                            include_qc=not self.v_hideqc.get()):
                statuses = (r["delivery"] or "").split(",") if r["delivery"] else []
                state = sync_status.lab_state(statuses, bool(r["delivery_error"]), corrected=bool(r["revision"]))
                problem = (sync_status.NOT_ROUTED_REASON if state.state == sync_status.NOT_ROUTED
                           else one_line(r["delivery_error"]) if not state.synced else "")
                try:
                    when = datetime.fromisoformat(r["received_at"]).timestamp()
                except (TypeError, ValueError):
                    when = 0.0
                add(when, str(r["id"]), state, (
                    local_ts(r["received_at"]), self._device_name(r["device_id"]), _kind(r), r["specimen_id"] or "",
                    r["patient_id"] or "", r["patient_name"] or "", r["observation_count"],
                    f"▲ {r['abnormal_count']}" if r["abnormal_count"] else "", problem))
        # Imaging studies have no instrument of the analyzer list: shown unless one is picked
        store = self.engine.imaging_store() if show != "Lab results" and not device_id else None
        if store is not None:
            self._studies = {}
            for st in store.recent_studies(limit=500, search=search, since=since.timestamp() if since else None):
                state = self._study_state(st)
                iid = IMG_PREFIX + (st["study_instance_uid"] or "")
                self._studies[iid] = st
                modality = st["modalities"] or st["modality"] or ""
                n = st["instances"]
                add(st["last_received"], iid, state, (
                    datetime.fromtimestamp(st["last_received"]).strftime("%Y-%m-%d %H:%M:%S"),
                    self._imaging_device(st), "Imaging" + (f" {modality}" if modality else ""),
                    st["accession_number"] or "", st["patient_id"] or "", st["patient_name"] or "",
                    f"{n} image{'' if n == 1 else 's'}", "",
                    sync_status.NOT_ROUTED_REASON if state.state == sync_status.NOT_ROUTED
                    else "" if state.synced else self._study_problem(st)))
        rows.sort(key=lambda x: x[0], reverse=True)
        replace_rows(self.t_res, [r for _, r in rows])
        order = ((sync_status.SYNCED, "synced"), (sync_status.SENDING, "sending"),
                 (sync_status.RETRYING, "retrying"), (sync_status.HELD, "waiting for order"),
                 (sync_status.FAILED, "failed"), (sync_status.NOT_ROUTED, "not sent"))
        parts = [f"{tally[k]} {label}" for k, label in order if tally.get(k)]
        self.l_rsummary.configure(text=" · ".join(parts) or "Nothing received in this period")

    def _imaging_names(self) -> dict[str, str]:
        return {d.get("id"): d.get("name") or d.get("id") for d in (self.cfg.get("imaging") or {}).get("destinations") or []}

    def _imaging_device(self, st: dict[str, Any]) -> str:
        """Name the imaging device as configured (allowed devices), else by its AE title."""
        ae = st.get("calling_ae") or ""
        nodes = list((self.cfg.get("imaging") or {}).get("local_nodes") or [])
        if self.engine.imaging is not None:
            for group in (self.engine.imaging.settings.get("remote_nodes") or {}).values():
                nodes += group or []
        for node in nodes:
            if ae and node.get("ae_title") == ae and node.get("name"):
                return node["name"]
        return ae or st.get("station_name") or ""

    @staticmethod
    def _study_state(st: dict[str, Any]) -> sync_status.SyncState:
        counts: dict[str, int] = {}
        for entry in st["destinations"].values():
            for k, n in entry["counts"].items():
                counts[k] = counts.get(k, 0) + n
        has_error = any(e.get("last_error") for e in st["destinations"].values())
        return sync_status.imaging_state(counts, has_error)

    @staticmethod
    def _study_problem(st: dict[str, Any]) -> str:
        return one_line(next((e["last_error"] for e in st["destinations"].values() if e.get("last_error")), "") or "")

    def refresh_delivery(self) -> None:
        self._dirty["delivery"] = False
        status = self.engine.destination_status()
        names = {d["id"]: d.get("name", d["id"]) for d in self.cfg.get("destinations", [])}
        rows = []
        for d in self.cfg.get("destinations", []):
            st = status.get(d["id"], {})
            sched = d.get("schedule") or {}
            mode = sched.get("mode", "realtime")
            sched_text = "Real-time" if mode == "realtime" else (
                f"Every {sched.get('interval_minutes')} min" if mode == "interval" else f"cron {sched.get('cron')}")
            owner = plugins.lab_destination_owner(self.cfg, d.get("type", ""), only_enabled=False)
            if owner is not None:
                target = owner[0].describe_destination(d, owner[1])
                if not plugins.is_enabled(self.cfg, owner[0].id):
                    target += " (integration turned off)"
            else:
                target = d.get("url") or (f"{d.get('host')}:{d.get('port')}" if d.get("type") == "hl7_mllp"
                                          else d.get("folder", ""))
            tags = ("disabled",) if not d.get("enabled", True) else ("failed",) if st.get("failed") else ()
            rows.append((d["id"], (d.get("name"), d.get("type"), target, sched_text, st.get("pending", 0),
                                   st.get("sent", 0), st.get("failed", 0), one_line(st.get("last_error", ""))), tags))
        replace_rows(self.t_dst, rows)
        failed = []
        self._failures: dict[str, Any] = {}
        for f in self.db.failed_items():
            self._failures[str(f["id"])] = f
            failed.append((str(f["id"]), (local_ts(f["last_attempt_at"]), names.get(f["destination_id"], f["destination_id"]),
                                          f["specimen_id"] or "", self._device_name(f["device_id"]), f["attempts"],
                                          f["response_code"] or "", one_line(f["last_error"])), ()))
        replace_rows(self.t_fail, failed)
        self._show_failure()

    def refresh_imaging(self) -> None:
        self._dirty["imaging"] = False
        self._last_imaging = time.monotonic()
        img_cfg = self.cfg.get("imaging") or {}
        status = self.engine.imaging_status()
        if not img_cfg.get("enabled") or status is None or not status["running"]:
            self.l_img_state.configure(text="Imaging is off", style="CardPillNeutral.TLabel")
            self.l_img_queue.configure(
                text="Open 'Imaging settings…' to receive images from CT, MRI, X-ray and ultrasound devices and "
                     "forward them to a PACS, a DICOMweb server or another system.")
            if status is None:
                replace_rows(self.t_img, [])
                return
        elif status["error"]:
            self.l_img_state.configure(text=status["error"], style="CardPillDanger.TLabel")
        else:
            host, port = status["listening_on"] or ("", img_cfg.get("port"))
            nodes = status["allowed_nodes"]
            self.l_img_state.configure(
                style="CardPillOk.TLabel",
                text=f"●  Listening as {img_cfg.get('ae_title')} on port {port} · {len(nodes)} device(s) allowed"
                     + (f" ({', '.join(sorted({n.get('ae_title', '') for n in nodes})[:6])})" if nodes else "")
                     + (" · accepting any device" if img_cfg.get("accept_unknown_nodes") else ""))
        if status is not None:
            totals = status["counts"]["totals"]
            parts = [f"{status['counts']['received_24h']} image(s) in the last 24 h",
                     f"{totals['pending'] + totals['sending']} waiting to send", f"{totals['held']} waiting for an order",
                     f"{totals['failed']} failed"]
            for d in status["destinations"]:
                if d["last_error"]:
                    parts.append(f"{d['name']}: {d['last_error']}")
            if status.get("last_refused"):
                parts.append(f"Last refused: {status['last_refused']}")
            self.l_img_queue.configure(text=" · ".join(parts))
        rows = []
        names = self._imaging_names()
        self._studies = getattr(self, "_studies", {})
        for st in self.engine.imaging.store.recent_studies(limit=200):
            dests = st["destinations"]

            def summary(entry: dict[str, Any]) -> str:
                c = entry["counts"]
                if c.get("failed"):
                    return f"failed ({c['failed']})"
                if c.get("held"):
                    return "waiting for order"
                if c.get("pending") or c.get("sending"):
                    return "sending"
                return "delivered" if c.get("done") else ""

            problem = self._study_problem(st)
            delivery = " · ".join(f"{names.get(k, k)}: {summary(e) or '–'}" for k, e in sorted(dests.items())) or "–"
            state = self._study_state(st)
            iid = IMG_PREFIX + (st["study_instance_uid"] or "")
            self._studies[iid] = st
            rows.append((iid, (
                state.label, datetime.fromtimestamp(st["last_received"]).strftime("%Y-%m-%d %H:%M:%S"),
                st["patient_name"] or "", st["patient_id"] or "", st["accession_number"] or "",
                st["modalities"] or st["modality"] or "", st["study_description"] or "", st["study_date"] or "",
                self._imaging_device(st), st["instances"], delivery, problem), (state.tag,)))
        replace_rows(self.t_img, rows)

    def edit_imaging(self) -> None:
        dlg = ImagingDialog(self.root, self.cfg)
        self.root.wait_window(dlg)
        if dlg.result and self._commit(dlg.result):
            self.root.after(800, self.refresh_imaging)

    def retry_imaging_selected(self) -> None:
        sel = self._selected(self.t_img)
        if sel:
            self.retry_imaging(sel.removeprefix(IMG_PREFIX))

    def retry_imaging(self, study_uid: str | None) -> None:
        fut = self.engine.call(self.engine.retry_imaging(study_uid))
        fut.add_done_callback(lambda f: self._ui_calls.put(self._after_resend))

    def open_imaging_study(self, iid: str | None = None) -> None:
        """What was decoded from a study's headers, and where its images went."""
        iid = iid or self._selected(self.t_img)
        st = getattr(self, "_studies", {}).get(iid or "")
        if st is None:
            return
        state = self._study_state(st)
        failed = state.state in (sync_status.FAILED, sync_status.HELD, sync_status.RETRYING)
        win = ImagingStudyWindow(self.root, st, self._imaging_names(), state.label, self._imaging_device(st),
                                 on_retry=(lambda: self.retry_imaging(st["study_instance_uid"])) if failed else None)
        if self.simulating:
            win.title(f"SIMULATED (test data) · {win.title()}")

    def refresh_messages(self) -> None:
        self._dirty["messages"] = False
        rows = []
        for m in self.db.recent_messages(limit=1000):
            warn = m["warnings"] or ""
            rows.append((str(m["id"]), (local_ts(m["received_at"]), self._device_name(m["device_id"]),
                                        "in" if m["direction"] == "in" else "out", m["protocol"], m["message_type"],
                                        m["sender"] or "", m["size"] or 0, m["report_count"],
                                        warn.strip("[]").replace('"', "")), ("warn",) if warn else ()))
        replace_rows(self.t_msg, rows)

    # ================================================================== config changes
    def _commit(self, new_cfg: dict[str, Any], added: list[str] | None = None) -> bool:
        problems = validate(new_cfg)
        if problems:
            messagebox.showerror("Configuration problem", "\n".join(problems), parent=self.root)
            return False
        # Things that don't stop saving but would surprise someone later (results going nowhere, or twice)
        seen = set(delivery_notes(self.cfg))
        notes = [n for n in delivery_notes(new_cfg) if n not in seen]
        if added:
            notes.insert(0, "Added for you: " + ", ".join(added) + ".")
        try:
            self.mgr.save(new_cfg)
        except OSError as exc:
            messagebox.showerror("Could not save", str(exc), parent=self.root)
            return False
        self.cfg = self.mgr.snapshot()
        self.engine.call(self.engine.apply_config(self.cfg))
        self.statuses = {k: v for k, v in self.statuses.items() if any(d["id"] == k for d in self.cfg["devices"])}
        self.refresh_devices()
        self._dirty.update(results=True, delivery=True)
        self.refresh_delivery()
        if notes:
            messagebox.showinfo("Where results go", "\n\n".join(notes), parent=self.root)
        return True

    def _selected(self, tree: ttk.Treeview) -> str | None:
        sel = tree.selection()
        return sel[0] if sel else None

    def add_device(self) -> None:
        used = {int((d.get("transport") or {}).get("port", 0) or 0) for d in self.cfg.get("devices", [])}
        port = next(p for p in range(5000, 6000) if p not in used)
        dlg = DeviceDialog(self.root, new_device("generic_astm", port=port), is_new=True)
        self.root.wait_window(dlg)
        if dlg.result:
            cfg = copy.deepcopy(self.cfg)
            cfg["devices"].append(dlg.result)
            self._commit(cfg)

    def edit_device(self, did: str | None = None) -> None:
        did = did or self._selected(self.t_dev)
        if not did:
            return
        cfg = copy.deepcopy(self.cfg)
        idx = next(i for i, d in enumerate(cfg["devices"]) if d["id"] == did)
        dlg = DeviceDialog(self.root, cfg["devices"][idx], is_new=False)
        self.root.wait_window(dlg)
        if dlg.result:
            cfg["devices"][idx] = dlg.result
            self._commit(cfg)

    def remove_device(self, did: str | None = None) -> None:
        did = did or self._selected(self.t_dev)
        if not did:
            return
        name = self._device_name(did)
        if not messagebox.askyesno("Remove instrument", f"Stop reading from {name} and remove it?\n\n"
                                   "Results already received are kept.", parent=self.root):
            return
        cfg = copy.deepcopy(self.cfg)
        cfg["devices"] = [d for d in cfg["devices"] if d["id"] != did]
        for dest in cfg.get("destinations", []):
            dest["devices"] = [x for x in dest.get("devices", []) if x != did]
        self._commit(cfg)

    def toggle_device(self, did: str | None = None) -> None:
        did = did or self._selected(self.t_dev)
        if not did:
            return
        cfg = copy.deepcopy(self.cfg)
        for d in cfg["devices"]:
            if d["id"] == did:
                d["enabled"] = not d.get("enabled", True)
        self._commit(cfg)

    def restart_device(self, did: str | None = None) -> None:
        did = did or self._selected(self.t_dev)
        if did:
            self.engine.call(self.engine.restart_device(did))

    def _tester(self, dest: dict[str, Any]) -> None:
        self.l_status.configure(text=f"Testing {dest.get('name')}…")
        fut = self.engine.call(self.engine.test_destination(dest))

        def done(f) -> None:
            try:
                msg, ok = f.result(), True
            except Exception as exc:
                msg, ok = str(exc) or exc.__class__.__name__, False
            self.root.after(0, lambda: (messagebox.showinfo if ok else messagebox.showerror)(
                "Connection test", f"{dest.get('name')}: {msg}", parent=self.root))
            self.root.after(0, self._update_engine_button)

        fut.add_done_callback(done)

    def add_destination(self) -> None:
        dlg = DestinationDialog(self.root, new_destination("http"), self.cfg.get("devices", []), True, self._tester,
                                self.cfg)
        self.root.wait_window(dlg)
        if dlg.result:
            cfg = copy.deepcopy(self.cfg)
            cfg["destinations"].append(dlg.result)
            self._commit(cfg)

    def edit_destination(self) -> None:
        did = self._selected(self.t_dst)
        if not did:
            return
        cfg = copy.deepcopy(self.cfg)
        idx = next(i for i, d in enumerate(cfg["destinations"]) if d["id"] == did)
        dlg = DestinationDialog(self.root, cfg["destinations"][idx], cfg.get("devices", []), False, self._tester, cfg)
        self.root.wait_window(dlg)
        if dlg.result:
            cfg["destinations"][idx] = dlg.result
            self._commit(cfg)

    def remove_destination(self) -> None:
        did = self._selected(self.t_dst)
        if not did:
            return
        name = next((d.get("name") for d in self.cfg["destinations"] if d["id"] == did), did)
        if not messagebox.askyesno("Remove destination", f"Stop sending results to {name}?", parent=self.root):
            return
        cfg = copy.deepcopy(self.cfg)
        cfg["destinations"] = [d for d in cfg["destinations"] if d["id"] != did]
        self._commit(cfg)

    def test_selected_destination(self) -> None:
        did = self._selected(self.t_dst)
        dest = next((d for d in self.cfg["destinations"] if d["id"] == did), None)
        if dest:
            self._tester(dest)

    def flush_destination(self) -> None:
        did = self._selected(self.t_dst)
        if did:
            fut = self.engine.call(self.engine.flush_now(did))
            fut.add_done_callback(lambda f: self.root.after(0, self.refresh_delivery))

    def retry_failed(self) -> None:
        did = self._selected(self.t_dst)
        fut = self.engine.call(self.engine.retry_failed(did))
        fut.add_done_callback(lambda f: self.root.after(300, self.refresh_delivery))

    def retry_selected(self) -> None:
        ids = [int(i) for i in self.t_fail.selection()]
        if ids:
            fut = self.engine.call(self.engine.retry_failed(None, ids))
            fut.add_done_callback(lambda f: self.root.after(300, self.refresh_delivery))

    def edit_settings(self) -> None:
        dlg = SettingsDialog(self.root, self.cfg, self.mgr.secrets.available, simulating=self.simulating)
        self.root.wait_window(dlg)
        if dlg.simulation_requested:
            self.leave_simulation() if self.simulating else self.enter_simulation()
            return
        if dlg.result:
            old_theme = self.cfg.get("theme")
            old_size = self.cfg.get("list_text_size")
            if self._commit(dlg.result, dlg.added):
                logging.getLogger("labsync").setLevel(self.cfg.get("log_level", "INFO"))
                self.root.title(simview.title_for(self.cfg.get("app_name", "LabSync"), self.simulating))
                self.l_instance.configure(text=self.cfg.get("instance_id", ""))
                if self.cfg.get("theme") != old_theme or self.cfg.get("list_text_size") != old_size:
                    theme.apply(self.root, self.cfg.get("theme", "system"), self.cfg.get("list_text_size", "normal"))
                self._update_links()

    # ================================================================== viewers
    def open_report(self, report_id: int | None = None) -> None:
        rid = str(report_id) if report_id is not None else self._selected(self.t_res)
        if not rid:
            return
        if rid.startswith(IMG_PREFIX):
            self.open_imaging_study(rid)
            return
        report = self.db.load_report(int(rid), with_attachments=True)
        if report is None:
            return
        row = self.db.query("SELECT device_id, received_at FROM reports WHERE id=?", (int(rid),))[0]
        raw, _ = self.db.report_message_raw(int(rid))
        dests = {d["id"]: d.get("name", d["id"]) for d in self.cfg.get("destinations", [])}

        def resend(dest_id: str) -> None:
            self.engine.call(self.engine.resend_reports([int(rid)], dest_id))
            self._dirty["results"] = True

        win = ReportWindow(self.root, report, {"device": self._device_name(row["device_id"]),
                                               "received_at": row["received_at"]},
                           raw, self.db.report_delivery(int(rid)), dests, resend,
                           corrections=self.db.report_corrections(int(rid)),
                           on_correct=lambda: self.correct_report(int(rid)))
        if self.simulating:
            win.title(f"SIMULATED (test data) · {win.title()}")

    def correct_report(self, report_id: int | None = None) -> None:
        """Fix the patient, specimen or a value of a result that was entered wrongly on the instrument."""
        if report_id is None:
            sel = self._selected(self.t_res) or ""
            if sel.startswith(IMG_PREFIX):
                messagebox.showinfo("Correct", "Imaging studies are corrected on the imaging device or in the PACS: "
                                    "fix the patient or accession there and send the study again. LabSync replaces "
                                    "the images it already has.", parent=self.root)
                return
            report_id = int(sel or 0) or None
        rid = report_id
        if rid is None:
            return
        report = self.db.load_report(rid)
        if report is None:
            return
        row = self.db.query("SELECT device_id, received_at FROM reports WHERE id=?", (rid,))[0]
        names = {d["id"]: d.get("name", d["id"]) for d in self.cfg.get("destinations", [])}
        delivered = [names.get(d["destination_id"], d["destination_id"]) for d in self.db.report_delivery(rid)
                     if d["status"] == "sent"]

        def save(changes: dict[str, Any]) -> dict[str, Any]:
            result = self.db.correct_report(rid, **changes)
            logging.getLogger("labsync.engine").info(
                "result %s corrected (revision %d) by %s: %s", rid, result["revision"], changes["corrected_by"],
                "; ".join(f"{c['field']} {c['old']!r} -> {c['new']!r}" for c in result["changes"]))
            self.engine.call(self.engine.wake_destinations(result["queued"]))
            return result

        dlg = CorrectReportDialog(self.root, report, {"device": self._device_name(row["device_id"]),
                                                      "received_at": row["received_at"]},
                                  delivered, save, corrected_by=getattr(self, "_corrected_by", ""),
                                  simulating=self.simulating)
        self.root.wait_window(dlg)
        if dlg.result:
            self._corrected_by = dlg.result["corrected_by"]
            self._dirty["results"] = self._dirty["delivery"] = True
            self._refresh_current()

    def _show_failure(self) -> None:
        """Full error text of the selected failed delivery, under the list."""
        sel = self.t_fail.selection()
        f = getattr(self, "_failures", {}).get(sel[0]) if sel else None
        if f is not None:
            text = f"{f['specimen_id'] or 'Result'}: {f['last_error'] or 'no error was recorded'}"
        elif self.t_fail.get_children(""):
            text = "Select a failed delivery to read its full error here. Right-click for more."
        else:
            text = "Nothing has failed."
        if self.t_fail_detail.get("1.0", "end-1c") != text:
            self.t_fail_detail.configure(state="normal")
            self.t_fail_detail.delete("1.0", "end")
            self.t_fail_detail.insert("1.0", text)
            self.t_fail_detail.configure(state="disabled")

    def _report_rows(self, ids: tuple[str, ...]) -> list[dict[str, Any]]:
        keys = list(self.t_res["columns"])
        return [dict(zip(keys, self.t_res.item(i, "values"), strict=False)) for i in ids if self.t_res.exists(i)]

    def _results_menu(self, menu: tk.Menu, ids: tuple[str, ...]) -> None:
        """Right-click on Results: open, send again, copy."""
        studies = [i for i in ids if i.startswith(IMG_PREFIX)]
        if studies:
            self._imaging_menu(menu, ids, studies)
            return
        report_ids = [int(i) for i in ids]
        rows = self._report_rows(ids)
        many = len(report_ids) > 1
        menu.add_command(label="Open", command=self.open_report, state="disabled" if many else "normal")
        menu.add_command(label="View raw message", command=lambda: self.open_report_message(report_ids[0]),
                         state="disabled" if many else "normal")
        menu.add_command(label="Correct patient, specimen or value…",
                         command=lambda: self.correct_report(report_ids[0]), state="disabled" if many else "normal")
        menu.add_separator()
        failed = self.db.failed_outbox_ids(report_ids)
        menu.add_command(label=f"Retry failed delivery ({len(failed)})" if many and failed else "Retry failed delivery",
                         command=lambda: self.retry_outbox(failed), state="normal" if failed else "disabled")
        dests = [d for d in self.cfg.get("destinations", []) if d.get("enabled", True)]
        what = f"{len(report_ids)} results" if many else "this result"
        if len(dests) == 1:
            d = dests[0]
            menu.add_command(label=f"Send again to {d.get('name', d['id'])}",
                             command=lambda: self.resend_results(report_ids, [d["id"]], what))
        elif dests:
            sub = tk.Menu(menu, tearoff=False)
            for d in dests:
                sub.add_command(label=d.get("name", d["id"]),
                                command=lambda d=d: self.resend_results(report_ids, [d["id"]], what))
            sub.add_separator()
            sub.add_command(label="All destinations",
                            command=lambda: self.resend_results(report_ids, [d["id"] for d in dests], what))
            menu.add_cascade(label="Send again to", menu=sub)
        else:
            menu.add_command(label="Send again (no destination is turned on)", state="disabled")
        menu.add_separator()
        for key, label in (("specimen", "Copy specimen ID"), ("pid", "Copy patient ID"),
                           ("problem", "Copy delivery problem")):
            values = [str(r.get(key, "")) for r in rows if r.get(key)]
            menu.add_command(label=label, command=lambda v=values: copy_text(self.root, "\n".join(v)),
                             state="normal" if values else "disabled")

    def _imaging_menu(self, menu: tk.Menu, ids: tuple[str, ...], studies: list[str]) -> None:
        """Right-click on imaging studies in Results."""
        known = [self._studies[i] for i in studies if i in getattr(self, "_studies", {})]
        menu.add_command(label="Open", command=lambda: self.open_imaging_study(studies[0]),
                         state="normal" if len(ids) == 1 else "disabled")
        stuck = [st for st in known if self._study_state(st).state in sync_status.NEEDS_ATTENTION]

        def retry() -> None:
            for st in stuck:
                self.retry_imaging(st["study_instance_uid"])

        menu.add_command(label="Retry delivery" if len(stuck) < 2 else f"Retry delivery ({len(stuck)} studies)",
                         command=retry, state="normal" if stuck else "disabled")
        menu.add_separator()
        rows = self._report_rows(ids)
        for key, label in (("specimen", "Copy accession number"), ("pid", "Copy patient ID"),
                           ("problem", "Copy delivery problem")):
            values = [str(r.get(key, "")) for r in rows if r.get(key)]
            menu.add_command(label=label, command=lambda v=values: copy_text(self.root, "\n".join(v)),
                             state="normal" if values else "disabled")

    def clear_synced(self) -> None:
        """Delete every result and imaging study that reached all its destinations, after confirming."""
        counts = self.engine.synced_counts()
        space = ("simulation (test) data only; real results are not touched" if self.simulating
                 else "real data only; simulation test data is kept apart and not touched")
        if not counts["results"] and not counts["studies"]:
            messagebox.showinfo("Clear synced", "Nothing to clear: no result or imaging study has been delivered "
                                "to all of its destinations yet.", parent=self.root)
            return
        what = []
        if counts["results"]:
            what.append(f"{counts['results']} lab result{'' if counts['results'] == 1 else 's'}")
        if counts["studies"]:
            what.append(f"{counts['studies']} imaging stud{'y' if counts['studies'] == 1 else 'ies'} "
                        f"({counts['images']} image{'' if counts['images'] == 1 else 's'}, files included)")
        if not messagebox.askyesno(
                "Clear synced data",
                f"Delete {' and '.join(what)} that synced to every destination?\n\n"
                "Anything still sending, retrying, waiting for an order, failed or not sent is kept. "
                f"This works on {space}.\n\nThis cannot be undone.", icon="warning", default="no",
                parent=self.root):
            return

        def done(fut) -> None:
            try:
                n = fut.result()
                text = (f"Cleared {n['results']} synced result(s) and {n['studies']} imaging study(ies) "
                        f"({n['images']} image(s))")
            except Exception as exc:  # shown, not raised: this runs on the window's thread
                log.exception("clear synced failed")
                text = f"Could not clear synced data: {exc}"
            self._ui_calls.put(lambda: (self.l_status.configure(text=text), self._after_resend()))

        self.engine.call(self.engine.clear_synced()).add_done_callback(done)

    def _failed_menu(self, menu: tk.Menu, ids: tuple[str, ...]) -> None:
        """Right-click on Failed deliveries."""
        failures = [self._failures[i] for i in ids if i in getattr(self, "_failures", {})]
        menu.add_command(label="Retry" if len(ids) == 1 else f"Retry {len(ids)} deliveries", command=self.retry_selected)
        menu.add_command(label="Open result", command=lambda: self.open_report(int(failures[0]["report_id"])),
                         state="normal" if len(failures) == 1 else "disabled")
        menu.add_separator()
        menu.add_command(label="Copy error", command=lambda: copy_text(
            self.root, "\n".join(f["last_error"] or "" for f in failures)))
        menu.add_command(label="Copy specimen ID", command=lambda: copy_text(
            self.root, "\n".join(f["specimen_id"] or "" for f in failures)))

    def _destination_menu(self, menu: tk.Menu, ids: tuple[str, ...]) -> None:
        """Right-click on a destination."""
        last = self.t_dst.set(ids[0], "last") if ids else ""
        failed = self.t_dst.set(ids[0], "failed") if ids else 0
        menu.add_command(label="Test connection", command=self.test_selected_destination)
        menu.add_command(label="Send now", command=self.flush_destination)
        menu.add_command(label="Retry failed", command=self.retry_failed,
                         state="normal" if str(failed) not in ("", "0") else "disabled")
        menu.add_separator()
        menu.add_command(label="Edit…", command=self.edit_destination)
        menu.add_command(label="Copy last error", command=lambda: copy_text(self.root, last),
                         state="normal" if last else "disabled")

    def retry_outbox(self, outbox_ids: list[int]) -> None:
        """Put failed deliveries back in the queue (as 'Retry failed' does)."""
        if not outbox_ids:
            return
        fut = self.engine.call(self.engine.retry_failed(None, outbox_ids))
        fut.add_done_callback(lambda f: self.root.after(300, self._after_resend))

    def resend_results(self, report_ids: list[int], dest_ids: list[str], what: str = "") -> None:
        """Queue results again for these destinations (as the result window's Resend does)."""
        if not report_ids or not dest_ids:
            return
        delivered = self.db.query(
            f"SELECT COUNT(*) AS n FROM outbox WHERE status='sent' AND report_id IN ({','.join('?' * len(report_ids))})"
            f" AND destination_id IN ({','.join('?' * len(dest_ids))})", [*report_ids, *dest_ids])[0]["n"]
        if delivered and not messagebox.askyesno(
                "Send again",
                f"{what.capitalize() or 'This result'} already went through to that destination"
                f"{'' if delivered == 1 else f' ({delivered} deliveries)'}. Sending again may create a duplicate "
                "there.\n\nSend again anyway?", parent=self.root):
            return
        futures = [self.engine.call(self.engine.resend_reports(report_ids, d)) for d in dest_ids]
        futures[-1].add_done_callback(lambda f: self.root.after(300, self._after_resend))

    def _after_resend(self) -> None:
        self._dirty["results"] = self._dirty["delivery"] = self._dirty["imaging"] = True
        self._refresh_current()

    def open_report_message(self, report_id: int) -> None:
        raw, protocol = self.db.report_message_raw(report_id)
        rows = self._report_rows((str(report_id),))
        title = " · ".join(str(rows[0].get(k, "")) for k in ("device", "time", "specimen")) if rows else "Message"
        RawMessageWindow(self.root, f"{title} · {protocol}", raw)

    def open_message(self) -> None:
        mid = self._selected(self.t_msg)
        if mid:
            values = self.t_msg.item(mid, "values")
            RawMessageWindow(self.root, f"{values[1]} · {values[0]} · {values[3]}", self.db.message_raw(int(mid)))

    def export_results(self) -> None:
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile=f"labsync-results-{datetime.now():%Y%m%d}.csv")
        if not path:
            return
        ids = [int(i) for i in self.t_res.get_children("") if not i.startswith(IMG_PREFIX)]
        keys = list(self.t_res["columns"])
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["received_at", "instrument", "specimen_id", "patient_id", "patient_name", "qc", "code", "name",
                        "value", "units", "reference_range", "flags", "status", "observed_at", "sync_status"])
            for rid in ids:
                rep = self.db.load_report(rid)
                if rep is None:
                    continue
                meta = dict(zip(keys, self.t_res.item(str(rid), "values"), strict=False))
                sync = str(meta.get("status", "")).lstrip("✓✕⚠…– ").strip()
                for o in rep.observations:
                    w.writerow([meta.get("time", ""), meta.get("device", ""), rep.specimen.id, rep.patient.id,
                                rep.patient.name.full, "Y" if rep.is_qc else "", o.code, o.name, o.value, o.units,
                                o.reference_range, " ".join(o.flags), o.status, o.observed_at, sync])
        self.l_status.configure(text=f"Exported {len(ids)} reports to {path}")

    # ================================================================== app lifecycle
    def toggle_engine(self) -> None:
        if self.engine.running:
            if not messagebox.askyesno("Stop receiving", "Instruments will not be read until you start again. Continue?",
                                       parent=self.root):
                return
            self.engine.call(self.engine.stop())
        else:
            self.engine.call(self.engine.start())
        self.root.after(500, self._update_engine_button)

    def check_updates(self, silent: bool) -> None:
        def work() -> None:
            try:
                info = updater.check()
            except Exception as exc:
                log.warning("update check failed: %r", exc)
                err = updater.describe_error(exc)
                if not silent:
                    self.root.after(0, lambda: messagebox.showerror("Updates", err, parent=self.root))
                return
            self.root.after(0, lambda: self._offer_update(info, silent))

        threading.Thread(target=work, daemon=True).start()

    def _offer_update(self, info, silent: bool) -> None:
        if info is None:
            if not silent:
                messagebox.showinfo("Updates", f"LabSync {__version__} is the latest version.", parent=self.root)
            return
        if not messagebox.askyesno("Update available",
                                   f"LabSync {info.version} is available (you have {__version__}).\n\n"
                                   "Download and install it now? LabSync will close while it installs.", parent=self.root):
            return

        def work() -> None:
            try:
                path = updater.download(info, paths.updates_dir())
            except Exception as exc:
                err = str(exc)
                self.root.after(0, lambda: (messagebox.showwarning("Update", f"{err}\n\nOpening the release page instead.",
                                                                   parent=self.root), webbrowser.open(info.page_url)))
                return
            self.root.after(0, lambda: (updater.launch_installer(path), self.quit()))

        self.l_status.configure(text=f"Downloading LabSync {info.version}…")
        threading.Thread(target=work, daemon=True).start()

    def about(self) -> None:
        messagebox.showinfo("About LabSync", f"LabSync {__version__}\n\nLaboratory instrument integration.\n"
                                             f"Data folder: {paths.data_home()}"
                                             + ("\n\nSIMULATION MODE (test data only)" if self.simulating else "")
                                             + f"\n\n{credits.summary()}\n\n{credits.PROJECT_URL}",
                            parent=self.root)

    # ================================================================== simulation
    def enter_simulation(self) -> None:
        if self.simulating:
            return
        dlg = simview.ConfirmSimulation(self.root)
        self.root.wait_window(dlg)
        if dlg.result:
            self._switch_mode(True)

    def leave_simulation(self) -> None:
        if self.simulating and simview.confirm_leave(self.root):
            self._switch_mode(False)

    def _switch_mode(self, on: bool) -> None:
        try:
            simulation.set_mode(on)
        except Exception as exc:
            log.exception("could not switch simulation mode")
            messagebox.showerror("LabSync", f"Could not switch simulation mode: {exc}", parent=self.root)
            return
        log.warning("simulation mode turned %s; restarting", "on" if on else "off")
        try:
            kw: dict[str, Any] = {"close_fds": True}
            if sys.platform == "win32":
                kw["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                kw["start_new_session"] = True
            subprocess.Popen(simulation.relaunch_command(os.getpid()), **kw)  # noqa: S603
        except Exception as exc:
            log.exception("could not restart LabSync")
            messagebox.showinfo("LabSync", f"Simulation mode is now {'on' if on else 'off'}. LabSync could not "
                                f"restart itself ({exc}); start it again to switch.", parent=self.root)
        self.quit()

    def make_test_data(self) -> None:
        if not self.simulating:
            return
        if self._sim_dialog is not None and self._sim_dialog.winfo_exists():
            self._sim_dialog.lift()
            return
        self._sim_dialog = simview.SimulationDialog(self.root, self.cfg.get("devices", []), self.engine.imaging_on,
                                                    self._sim_lab, self._sim_images)

    def _sim_status(self, text: str) -> None:
        dlg = self._sim_dialog
        if dlg is not None and dlg.winfo_exists():
            dlg.status(text)
        self.l_status.configure(text=text)

    def _sim_lab(self, device: dict[str, Any], count: int, samples: list[str], patient: str, abnormal: float) -> None:
        engine = self.engine

        async def run() -> int:
            loop = asyncio.get_running_loop()
            msgs = await loop.run_in_executor(None, lambda: simulation.lab_messages(
                device, count, sample_ids=samples, patient_id=patient, abnormal_rate=abnormal))
            for m in msgs:
                await engine.inject(m, device)
            return sum(len(m.reports) for m in msgs)

        def done(fut) -> None:
            try:
                n = fut.result()
                text = f"Made {n} simulated result(s) for {device.get('name')}; they are being sent now (Delivery page)."
            except Exception as exc:
                log.exception("simulation failed")
                text = f"Could not make test results: {exc}"
            self._ui_calls.put(lambda: (self._sim_status(text), self._dirty.update(results=True, delivery=True)))

        self.engine.call(run()).add_done_callback(done)

    def _sim_images(self, modality: str, images: int, accession: str, patient: str) -> None:
        engine = self.engine

        async def run() -> int:
            loop = asyncio.get_running_loop()
            items = await loop.run_in_executor(None, lambda: simulation.dicom_study(
                modality, images, accession=accession, patient_id=patient))
            return await engine.inject_images(items)

        def done(fut) -> None:
            try:
                n = fut.result()
                text = f"Made a simulated {modality} study ({n} image(s)); it is being sent now (Imaging page)."
            except Exception as exc:
                log.exception("simulation failed")
                text = f"Could not make test images: {exc}"
            self._ui_calls.put(lambda: (self._sim_status(text), self._dirty.update(imaging=True)))

        self.engine.call(run()).add_done_callback(done)

    def show(self) -> None:
        self.root.after(0, self._bring_to_front)

    def _bring_to_front(self) -> None:
        if self.quitting:
            return
        self.root.deiconify()
        if self.root.state() == "iconic":
            self.root.state("normal")
        self.root.lift()
        # Windows won't raise a window over the active app on request; a brief topmost does.
        try:
            self.root.attributes("-topmost", True)
            self.root.after(300, lambda: self.root.attributes("-topmost", False))
        except tk.TclError:
            pass
        self.root.focus_force()

    def request_show(self, timeout: float = 2.5) -> bool:
        """Called from another thread when LabSync is launched again: show this window.

        Returns once the main loop has actually shown it, or False if the window is not responding.
        """
        if self.quitting:
            return False
        done = threading.Event()
        self._show_requests.put(done)
        return done.wait(timeout)

    def request_quit(self) -> bool:
        """Called from another thread (the installer runs ``labsync-cli quit``): exit cleanly."""
        self._quit_requested.set()
        return True

    def on_close(self) -> None:
        if self.cfg.get("minimize_to_tray", True) and (self.tray.available or sys.platform == "darwin"):
            if sys.platform == "darwin":
                self.root.withdraw()
            else:
                self.root.withdraw()
                self.tray.notify("LabSync is still receiving results. Right-click the tray icon to quit.")
            return
        self.quit()

    def quit(self) -> None:
        if self.quitting:
            return
        self.quitting = True
        self.l_status.configure(text="Shutting down…")
        self.root.update_idletasks()
        self.tray.stop()
        self.engine.shutdown_thread()
        # Destroy the window now, which also cancels its pending timers, and leave closing the
        # database to run() once the main loop has ended. Closing it here let a refresh timer
        # that was already due read the closed database ("Cannot operate on a closed database").
        self.root.destroy()


def _open_path(path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])  # noqa: S603,S607
        else:
            subprocess.Popen(["xdg-open", str(path)])  # noqa: S603,S607
    except Exception as exc:
        messagebox.showerror("LabSync", f"Could not open {path}: {exc}")


def run(mgr: ConfigManager, minimized: bool = False, instance=None) -> int:
    cfg = mgr.data
    from ..app import open_database

    db = open_database()
    engine = Engine(cfg, db)
    engine.start_in_thread()
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    theme.apply(root, cfg.get("theme", "system"), cfg.get("list_text_size", "normal"))
    window = MainWindow(root, mgr, engine, db)
    for problem in validate(cfg):
        log.warning("configuration: %s", problem)
    for note in delivery_notes(cfg):
        log.warning("delivery: %s", note)
    if cfg.get("auto_start", True):
        engine.call(engine.start())
    if minimized or cfg.get("start_minimized", False):
        root.withdraw() if window.tray.available or sys.platform == "darwin" else root.iconify()
    if instance is not None:  # a second launch brings this window forward instead of failing
        instance.on_show = window.request_show
        instance.on_quit = window.request_quit
        instance.start()
    log.info("LabSync %s started (data folder %s, process %s)", __version__, paths.app_home(), os.getpid())
    try:
        root.mainloop()
    finally:
        if instance is not None:
            instance.stop()
        if not window.quitting:
            window.engine.shutdown_thread()
        db.close()
    return 0
