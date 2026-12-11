"""Instruments as a grid of cards: what each one listens on and who is connected to it.

One card per instrument (and one for the imaging node when it is on). A card
shows the state, the port or link it uses, the devices connected to it right
now, message counts and buttons for the common actions. Cards are built once
and then updated in place, so a status change only rewrites the labels that
changed; the grid reflows its columns when the window is resized.
"""

from __future__ import annotations

import sys
import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass, field
from tkinter import ttk

from . import theme
from .common import PAD

MIN_CARD_WIDTH = 330
MAX_PEERS_SHOWN = 5

PILL = {"ok": "CardPillOk.TLabel", "warn": "CardPillWarn.TLabel", "danger": "CardPillDanger.TLabel",
        "neutral": "CardPillNeutral.TLabel", "accent": "CardPillAccent.TLabel"}


@dataclass
class Tile:
    key: str
    kind: str  # "device" | "imaging"
    title: str
    subtitle: str
    state: str
    tone: str  # ok | warn | danger | neutral
    endpoint: str  # "Listening on port 5000"
    endpoint_hint: str = ""
    peers_title: str = "Connected devices"
    peers: list[str] = field(default_factory=list)
    peers_empty: str = "None connected"
    stats: str = ""
    problem: str = ""
    enabled: bool = True


class _Card:
    def __init__(self, grid: DeviceGrid, tile: Tile):
        self.grid = grid
        self.key = tile.key
        self.kind = tile.kind
        self._shown: dict[str, object] = {}
        f = ttk.Frame(grid.inner, style="Card.TFrame", padding=theme.CARD_PAD)
        self.frame = f
        head = ttk.Frame(f, style="Inner.TFrame")
        head.pack(fill="x", padx=4)
        self.l_title = ttk.Label(head, style="CardSection.TLabel")
        self.l_title.pack(side="left", anchor="w")
        self.l_state = ttk.Label(head, style="CardPillNeutral.TLabel")
        self.l_state.pack(side="right", anchor="e")
        self.l_sub = ttk.Label(f, style="CardHint.TLabel", wraplength=MIN_CARD_WIDTH - 40, justify="left")
        self.l_sub.pack(anchor="w", padx=4, pady=(2, PAD))
        self.l_endpoint = ttk.Label(f, style="CardStrong.TLabel")
        self.l_endpoint.pack(anchor="w", padx=4)
        self.l_endpoint_hint = ttk.Label(f, style="CardHint.TLabel", wraplength=MIN_CARD_WIDTH - 40, justify="left")
        self.l_endpoint_hint.pack(anchor="w", padx=4)
        self.l_peers_title = ttk.Label(f, style="CardHint.TLabel")
        self.l_peers_title.pack(anchor="w", padx=4, pady=(PAD, 2))
        self.peer_box = ttk.Frame(f, style="Inner.TFrame")
        self.peer_box.pack(fill="x", padx=4)
        self.peer_labels: list[ttk.Label] = []
        self.l_stats = ttk.Label(f, style="CardHint.TLabel", justify="left")
        self.l_stats.pack(anchor="w", padx=4, pady=(PAD, 0))
        self.l_problem = ttk.Label(f, style="CardDanger.TLabel", justify="left", wraplength=MIN_CARD_WIDTH - 40)
        self.buttons = ttk.Frame(f, style="Inner.TFrame")
        self.buttons.pack(fill="x", padx=4, pady=(PAD, 0))
        self.b_toggle: ttk.Button | None = None
        if tile.kind == "device":
            self._button("Edit", lambda: grid.on_edit(self.key))
            self.b_toggle = self._button("Pause", lambda: grid.on_toggle(self.key))
            self._button("Reconnect", lambda: grid.on_reconnect(self.key))
            self._button("Results", lambda: grid.on_results(self.key))
        else:
            self._button("Imaging settings…", grid.on_imaging_settings)
            self._button("Open", grid.on_open_imaging)
        for w in (f, head, self.l_title, self.l_sub, self.l_endpoint, self.l_endpoint_hint, self.l_peers_title,
                  self.peer_box, self.l_stats, self.l_problem):
            self._clickable(w)
        self.update(tile, selected=False)

    def _button(self, text: str, cmd: Callable[[], None]) -> ttk.Button:
        b = ttk.Button(self.buttons, text=text, command=cmd, takefocus=False)
        b.pack(side="left", padx=(0, 4))
        return b

    def _clickable(self, w: tk.Misc) -> None:
        w.bind("<Button-1>", lambda e: self.grid.on_select(self.key), add="+")
        w.bind("<Double-1>", lambda e: self.grid.on_edit(self.key) if self.kind == "device"
               else self.grid.on_imaging_settings(), add="+")

    def _set(self, name: str, widget: ttk.Label | ttk.Button, **kw: object) -> None:
        value = tuple(sorted(kw.items()))
        if self._shown.get(name) != value:
            self._shown[name] = value
            widget.configure(**kw)

    def update(self, t: Tile, selected: bool) -> None:
        self._set("title", self.l_title, text=t.title,
                  style="CardTitleAccent.TLabel" if selected else "CardSection.TLabel")
        self._set("state", self.l_state, text=f"●  {t.state}", style=PILL.get(t.tone, PILL["neutral"]))
        self._set("sub", self.l_sub, text=t.subtitle)
        self._set("endpoint", self.l_endpoint, text=t.endpoint)
        self._set("endpoint_hint", self.l_endpoint_hint, text=t.endpoint_hint)
        count = f" · {len(t.peers)}" if t.peers else ""
        self._set("peers_title", self.l_peers_title, text=f"{t.peers_title}{count}")
        self._set("stats", self.l_stats, text=t.stats)
        if self.b_toggle is not None:
            self._set("toggle", self.b_toggle, text="Pause" if t.enabled else "Resume")
        lines = t.peers[:MAX_PEERS_SHOWN] or [t.peers_empty]
        if len(t.peers) > MAX_PEERS_SHOWN:
            lines.append(f"+{len(t.peers) - MAX_PEERS_SHOWN} more")
        if self._shown.get("peers") != (tuple(lines), bool(t.peers)):
            self._shown["peers"] = (tuple(lines), bool(t.peers))
            while len(self.peer_labels) < len(lines):
                lbl = ttk.Label(self.peer_box, style="Card.TLabel")
                lbl.pack(anchor="w")
                self._clickable(lbl)
                self.peer_labels.append(lbl)
            while len(self.peer_labels) > len(lines):
                self.peer_labels.pop().destroy()
            dot = theme.icon("dot", 14, "ok")
            for lbl, text in zip(self.peer_labels, lines, strict=True):
                connected = bool(t.peers) and not text.startswith("+")
                lbl.configure(text=f" {text}" if connected else text, image=dot if connected else "",
                              compound="left", style="Card.TLabel" if connected else "CardHint.TLabel")
        if self._shown.get("problem") != t.problem:
            self._shown["problem"] = t.problem
            if t.problem:
                self.l_problem.configure(text=t.problem)
                self.l_problem.pack(anchor="w", padx=4, pady=(4, 0), before=self.buttons)
            else:
                self.l_problem.pack_forget()

    def destroy(self) -> None:
        self.frame.destroy()


class DeviceGrid(ttk.Frame):
    def __init__(self, parent: tk.Misc, *, on_select: Callable[[str], None], on_edit: Callable[[str], None],
                 on_toggle: Callable[[str], None], on_reconnect: Callable[[str], None],
                 on_results: Callable[[str], None], on_imaging_settings: Callable[[], None],
                 on_open_imaging: Callable[[], None], empty_text: str = ""):
        super().__init__(parent)
        self.on_select_cb = on_select
        self.on_edit = on_edit
        self.on_toggle = on_toggle
        self.on_reconnect = on_reconnect
        self.on_results = on_results
        self.on_imaging_settings = on_imaging_settings
        self.on_open_imaging = on_open_imaging
        self.selected: str | None = None
        self.cards: dict[str, _Card] = {}
        self.order: list[str] = []
        self._tiles: dict[str, Tile] = {}
        self._columns = 0
        self._width = 0
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0, background=theme.color("bg"))
        self.scroll = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = ttk.Frame(self.canvas)
        self._win = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_resize)
        self.empty = ttk.Label(self.inner, text=empty_text, style="Hint.TLabel", wraplength=600, justify="left")
        self.canvas.bind("<Enter>", lambda e: self._wheel(True))
        self.canvas.bind("<Leave>", lambda e: self._wheel(False))
        theme.on_change(self.recolor)

    # ---------------------------------------------------------------- layout
    def recolor(self) -> None:
        try:
            self.canvas.configure(background=theme.color("bg"))
        except tk.TclError:
            return
        for card in self.cards.values():  # icons are per mode: redraw every card once
            card._shown.clear()
        self.show([self._tiles[k] for k in self.order if k in self._tiles])

    def _on_scroll(self, first: str, last: str) -> None:
        self.scroll.set(first, last)
        if float(first) <= 0.0 and float(last) >= 1.0:
            self.scroll.pack_forget()
        elif not self.scroll.winfo_ismapped():
            self.scroll.pack(side="right", fill="y", before=self.canvas)

    def _on_resize(self, event: tk.Event) -> None:
        self._width = event.width
        self.canvas.itemconfigure(self._win, width=event.width)
        self._reflow()

    def _reflow(self) -> None:
        """As many columns as fit cards at their natural width (never narrower than MIN_CARD_WIDTH)."""
        need = max([MIN_CARD_WIDTH] + [c.frame.winfo_reqwidth() + PAD // 2 for c in self.cards.values()])
        cols = max(1, self._width // need) if self._width > 1 else 3
        if cols != self._columns:
            self._columns = cols
            self._layout()

    def _layout(self) -> None:
        cols = max(1, self._columns or 3)
        for c in range(max(cols, 12)):
            self.inner.columnconfigure(c, weight=1 if c < cols else 0, uniform="tile" if c < cols else "")
        for i, key in enumerate(self.order):
            r, c = divmod(i, cols)
            self.cards[key].frame.grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else PAD // 2, 0),
                                       pady=(0, PAD // 2))

    def _wheel(self, on: bool) -> None:
        if on:
            if sys.platform.startswith("linux"):
                self.canvas.bind_all("<Button-4>", lambda e: self.canvas.yview_scroll(-3, "units"))
                self.canvas.bind_all("<Button-5>", lambda e: self.canvas.yview_scroll(3, "units"))
            else:
                step = 1 if sys.platform == "darwin" else 120
                self.canvas.bind_all("<MouseWheel>",
                                     lambda e: self.canvas.yview_scroll(int(-e.delta / step), "units"))
        else:
            for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.canvas.unbind_all(seq)

    # ---------------------------------------------------------------- content
    def on_select(self, key: str) -> None:
        self.select(key)
        self.on_select_cb(key)

    def select(self, key: str | None) -> None:
        if key == self.selected:
            return
        old, self.selected = self.selected, key
        for k in (old, key):
            if k in self.cards and k in self._tiles:
                self.cards[k].update(self._tiles[k], selected=k == self.selected)

    def show(self, tiles: list[Tile]) -> None:
        """Make the grid show ``tiles`` (in order). Existing cards are updated in place."""
        keys = [t.key for t in tiles]
        self._tiles = {t.key: t for t in tiles}
        for key in [k for k in self.cards if k not in self._tiles]:
            self.cards.pop(key).destroy()
        for t in tiles:
            card = self.cards.get(t.key)
            if card is None or card.kind != t.kind:
                if card is not None:
                    card.destroy()
                self.cards[t.key] = _Card(self, t)
            self.cards[t.key].update(t, selected=t.key == self.selected)
        if keys != self.order:
            self.order = keys
            self._layout()
            self.after_idle(self._reflow)  # new cards know their natural width once Tk has measured them
        if tiles:
            self.empty.grid_forget()
        else:
            self.empty.grid(row=0, column=0, columnspan=3, sticky="w", pady=PAD * 3)
