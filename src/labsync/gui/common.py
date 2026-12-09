"""Shared Tk helpers."""

from __future__ import annotations

import sys
import tkinter as tk
import tkinter.font as tkfont
from collections.abc import Callable
from datetime import datetime
from tkinter import ttk
from typing import Any

from . import theme

PAD = 8


def local_ts(iso: str | None, with_seconds: bool = True) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso))
    except ValueError:
        return str(iso)
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S" if with_seconds else "%Y-%m-%d %H:%M")


def one_line(text: object) -> str:
    """Cell text on one line: a list row only shows its first line, and errors often span several."""
    return " ".join(str(text or "").split())


def make_tree(parent: tk.Misc, columns: list[tuple], height: int = 12,
              selectmode: str = "extended", tooltips: bool = True) -> ttk.Treeview:
    """Treeview with scrollbars inside ``parent`` (which should be an empty frame).

    ``columns``: ``(key, title, width)`` or ``(key, title, width, weight)``. Widths are at 100 % and are
    scaled for the screen and the list text size. Columns then grow to fill the list: each takes a share
    of the spare width in proportion to its weight (default: its width if it is a wide, text column, so
    narrow number columns stay narrow). Give long text such as errors a big weight. Hovering a cell whose
    text doesn't fit shows all of it."""
    tree = ttk.Treeview(parent, columns=[c[0] for c in columns], show="headings", height=height,
                        selectmode=selectmode)
    spec = []
    for col in columns:
        key, title, width = col[:3]
        weight = col[3] if len(col) > 3 else (width if width >= 150 else 0)
        spec.append((key, title, width, weight))
        tree.heading(key, text=title, anchor="w", command=lambda k=key: sort_tree(tree, k, False))
        tree.column(key, width=theme.list_px(width), minwidth=theme.px(40), stretch=False, anchor="w")
    tree._ls_columns = spec  # type: ignore[attr-defined]
    tree._ls_fit = None  # type: ignore[attr-defined]
    tree.bind("<Configure>", lambda e: fit_columns(tree), add="+")

    def restyle() -> None:
        if tree.winfo_exists():
            tree._ls_fit = None  # type: ignore[attr-defined]
            fit_columns(tree)
        else:
            theme.remove_on_change(restyle)

    theme.on_change(restyle)
    tree.bind("<Destroy>", lambda e: theme.remove_on_change(restyle) if e.widget is tree else None, add="+")
    if tooltips:
        CellTip(tree)
    ys = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
    xs = ttk.Scrollbar(parent, orient="horizontal", command=tree.xview)
    tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
    tree.grid(row=0, column=0, sticky="nsew")
    ys.grid(row=0, column=1, sticky="ns")
    xs.grid(row=1, column=0, sticky="ew")
    parent.rowconfigure(0, weight=1)
    parent.columnconfigure(0, weight=1)
    return tree


def column_widths(spec: list[tuple], available: int, measure: Callable[[str], int]) -> list[int]:
    """Widths for ``spec`` (key, title, base width, weight) in ``available`` pixels.

    Each column gets at least its scaled base width and room for its heading; spare width is shared by
    weight (all to the last column if no column has a weight). If the list is narrower than that, the
    columns keep their base widths and the list scrolls sideways."""
    base = [max(theme.list_px(width), measure(title) + theme.px(30)) for _, title, width, _ in spec]
    extra = available - sum(base)
    if extra <= 0:
        return base
    weights = [w for *_, w in spec]
    total = sum(weights)
    if total <= 0:
        weights = [0] * (len(spec) - 1) + [1]
        total = 1
    out = [b + int(extra * w / total) for b, w in zip(base, weights, strict=True)]
    out[-1] += available - sum(out)  # rounding: fill exactly, so no sideways scrollbar shows
    return out


def fit_columns(tree: ttk.Treeview) -> None:
    """Size the columns to the list's current width (see ``make_tree``)."""
    spec = getattr(tree, "_ls_columns", None)
    if not spec:
        return
    try:
        available = tree.winfo_width()
    except tk.TclError:
        return
    if available <= 1 or getattr(tree, "_ls_fit", None) == available:
        return
    tree._ls_fit = available  # type: ignore[attr-defined]
    head = tkfont.Font(root=tree, font=theme.FONTS.get("table_head") or "TkDefaultFont")
    for (key, *_), width in zip(spec, column_widths(spec, available, head.measure), strict=True):
        tree.column(key, width=width)


class CellTip:
    """Shows the whole text of a list cell that is cut off, after the pointer rests on it."""

    DELAY = 450

    def __init__(self, tree: ttk.Treeview):
        self.tree = tree
        self.win: tk.Toplevel | None = None
        self.cell: tuple[str, str] | None = None
        self.job: str | None = None
        tree.bind("<Motion>", self._motion, add="+")
        tree.bind("<Leave>", lambda e: self.hide(), add="+")
        tree.bind("<ButtonPress>", lambda e: self.hide(), add="+")
        tree.bind("<MouseWheel>", lambda e: self.hide(), add="+")

    def _motion(self, event: tk.Event) -> None:
        tree = self.tree
        row = tree.identify_row(event.y)
        col = tree.identify_column(event.x)
        cell = (row, col) if row and col and tree.identify_region(event.x, event.y) == "cell" else None
        if cell == self.cell:
            return
        self.hide()
        self.cell = cell
        if cell is not None:
            self.job = tree.after(self.DELAY, lambda: self.show(event.x_root, event.y_root))

    def text(self) -> str:
        if self.cell is None:
            return ""
        row, col = self.cell
        try:
            index = int(col.lstrip("#")) - 1
            key = self.tree["displaycolumns"]
            key = self.tree["columns"][index] if key in ("#all", ("#all",)) else key[index]
            text = str(self.tree.set(row, key))
            width = int(self.tree.column(key, "width"))
        except (tk.TclError, ValueError, IndexError):
            return ""
        font = tkfont.Font(root=self.tree, font=theme.FONTS.get("table") or "TkDefaultFont")
        return text if font.measure(text) > width - theme.px(14) else ""

    def show(self, x: int, y: int) -> None:
        self.job = None
        text = self.text()
        if not text:
            return
        win = tk.Toplevel(self.tree)
        win.withdraw()
        win.overrideredirect(True)
        try:
            win.attributes("-topmost", True)
        except tk.TclError:
            pass
        c = theme.color
        win.configure(background=c("border"))
        tk.Label(win, text=text, justify="left", wraplength=theme.px(640), background=c("surface2"),
                 foreground=c("text"), font=theme.FONTS.get("table") or "TkDefaultFont", padx=theme.px(10),
                 pady=theme.px(6)).pack(padx=1, pady=1)
        win.update_idletasks()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        x = min(x + theme.px(12), sw - w - 4)
        y = y + theme.px(18) if y + theme.px(18) + h < sh else y - h - theme.px(8)
        win.geometry(f"+{max(0, x)}+{max(0, y)}")
        win.deiconify()
        self.win = win

    def hide(self) -> None:
        if self.job is not None:
            self.tree.after_cancel(self.job)
            self.job = None
        if self.win is not None:
            try:
                self.win.destroy()
            except tk.TclError:
                pass
            self.win = None
        self.cell = None


def bind_context_menu(tree: ttk.Treeview, build: Callable[[tk.Menu, tuple[str, ...]], None]) -> None:
    """Right-click (Control-click or two-finger click on a Mac) opens a menu for the rows under the pointer.

    A click on a row that isn't selected selects just that row first, as in a file manager. ``build`` fills
    the menu for the selected rows; an empty menu isn't shown."""

    def popup(event: tk.Event) -> str:
        row = tree.identify_row(event.y)
        if not row:
            return "break"
        if row not in tree.selection():
            tree.selection_set(row)
        tree.focus(row)
        menu = tk.Menu(tree, tearoff=False)
        build(menu, tuple(tree.selection()))
        if menu.index("end") is not None:
            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()
        return "break"

    if sys.platform == "darwin":
        tree.bind("<Button-2>", popup, add="+")
        tree.bind("<Control-Button-1>", popup, add="+")
    else:
        tree.bind("<Button-3>", popup, add="+")
    tree.bind("<Shift-F10>", lambda e: _menu_at_focus(tree, popup), add="+")
    for key in ("<App>", "<Menu>"):  # the menu key is App on Windows, Menu under X11
        try:
            tree.bind(key, lambda e: _menu_at_focus(tree, popup), add="+")
        except tk.TclError:
            pass


def _menu_at_focus(tree: ttk.Treeview, popup: Callable[[tk.Event], str]) -> str:
    """Keyboard: the menu key or Shift+F10 opens the menu at the focused row."""
    row = tree.focus() or (tree.selection() or ("",))[0]
    if not row:
        return "break"
    bbox = tree.bbox(row)
    if not bbox:
        tree.see(row)
        bbox = tree.bbox(row) or (0, 0, 0, 0)
    event = tk.Event()
    event.x, event.y = bbox[0] + theme.px(20), bbox[1] + bbox[3] // 2
    event.x_root, event.y_root = tree.winfo_rootx() + event.x, tree.winfo_rooty() + event.y
    return popup(event)


def copy_text(widget: tk.Misc, text: str) -> None:
    widget.clipboard_clear()
    widget.clipboard_append(text)


def _sort_key(v):
    try:
        return (0, float(v), "")
    except (TypeError, ValueError):
        return (1, 0.0, str(v).lower())


def sort_tree(tree: ttk.Treeview, col: str, reverse: bool) -> None:
    """Sort by a column (click a heading; click again to reverse). The sort is kept across refreshes."""
    rows = [(tree.set(k, col), k) for k in tree.get_children("")]
    rows.sort(key=lambda item: _sort_key(item[0]), reverse=reverse)
    for i, (_, k) in enumerate(rows):
        tree.move(k, "", i)
    tree._ls_sort = (col, reverse)  # type: ignore[attr-defined]
    tree._ls_order = [k for _, k in rows]  # type: ignore[attr-defined]
    tree.heading(col, command=lambda: sort_tree(tree, col, not reverse))


def replace_rows(tree: ttk.Treeview, rows: list[tuple[str, tuple, tuple[str, ...]]]) -> None:
    """Make the tree show ``rows``, touching only what changed.

    Refreshes run every few seconds on lists of up to a few thousand rows, so rebuilding the whole
    tree each time kept the UI busy. Instead we remember what each row showed last time and only
    insert new rows, delete gone ones and update rows whose text or colour changed. Selection and
    scroll position stay where they were. If the order of the rows that stay changed (rare: a new
    sort), the tree is rebuilt.
    """
    sort = getattr(tree, "_ls_sort", None)
    if sort is not None:
        columns = list(tree["columns"])
        if sort[0] in columns:
            idx = columns.index(sort[0])
            rows = sorted(rows, key=lambda r: _sort_key(r[1][idx] if idx < len(r[1]) else ""), reverse=sort[1])
    shown: dict[str, tuple[tuple, tuple]] = getattr(tree, "_ls_rows", None) or {}
    order: list[str] = getattr(tree, "_ls_order", None) or []
    wanted = {str(iid): (tuple(values), tuple(tags)) for iid, values, tags in rows}
    target = [str(iid) for iid, _, _ in rows]
    if len(wanted) != len(target) or list(tree.get_children("")) != order:
        rebuild = True  # duplicate ids, or someone else (a column sort) changed the tree
    else:
        kept = [i for i in order if i in wanted]
        rebuild = kept != [i for i in target if i in shown]
    if rebuild:
        selected = set(tree.selection())
        first = tree.yview()[0]
        tree.delete(*tree.get_children(""))
        for iid, values, tags in rows:
            tree.insert("", "end", iid=iid, values=values, tags=tags)
        keep = [i for i in selected if tree.exists(i)]
        if keep:
            tree.selection_set(keep)
        tree.yview_moveto(first)
    else:
        gone = [i for i in order if i not in wanted]
        if gone:
            tree.delete(*gone)
        for index, iid in enumerate(target):
            values, tags = wanted[iid]
            before = shown.get(iid)
            if before is None:
                tree.insert("", index, iid=iid, values=values, tags=tags)
            elif before != (values, tags):
                tree.item(iid, values=values, tags=tags)
    tree._ls_rows = wanted  # type: ignore[attr-defined]
    tree._ls_order = target  # type: ignore[attr-defined]


class Form(ttk.Frame):
    """Two-column label/field grid."""

    def __init__(self, parent: tk.Misc, **kw):
        super().__init__(parent, **kw)
        self.columnconfigure(1, weight=1)
        self._row = 0
        self.rows: dict[str, list[tk.Widget]] = {}

    def add(self, label: str, widget: tk.Widget, key: str | None = None, hint: str = "") -> tk.Widget:
        lbl = ttk.Label(self, text=label)
        lbl.grid(row=self._row, column=0, sticky="w", padx=(0, PAD), pady=3)
        widget.grid(row=self._row, column=1, sticky="ew", pady=3)
        items: list[tk.Widget] = [lbl, widget]
        if hint:
            h = ttk.Label(self, text=hint, style="Hint.TLabel", wraplength=420, justify="left")
            self._row += 1
            h.grid(row=self._row, column=1, sticky="w", pady=(0, 4))
            items.append(h)
        self.rows[key or label] = items
        self._row += 1
        return widget

    def section(self, title: str) -> None:
        lbl = ttk.Label(self, text=title, style="Section.TLabel")
        lbl.grid(row=self._row, column=0, columnspan=2, sticky="w", pady=(PAD, 2))
        self._row += 1

    def show(self, key: str, visible: bool) -> None:
        for w in self.rows.get(key, []):
            if visible:
                w.grid()
            else:
                w.grid_remove()


def work_area(widget: tk.Misc) -> tuple[int, int, int, int]:
    """``(x, y, width, height)`` of the usable part of the screen ``widget`` is on: without the taskbar,
    dock or menu bar. On Windows it is the monitor's own work area, in the same pixels Tk uses (LabSync is
    DPI aware, so at 150 % both are physical pixels)."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _MonitorInfo(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                            ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

            try:
                cx = widget.winfo_rootx() + widget.winfo_width() // 2
                cy = widget.winfo_rooty() + widget.winfo_height() // 2
            except tk.TclError:
                cx = cy = 0
            user32 = ctypes.windll.user32
            user32.MonitorFromPoint.restype = wintypes.HMONITOR
            user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
            monitor = user32.MonitorFromPoint(wintypes.POINT(cx, cy), 2)  # MONITOR_DEFAULTTONEAREST
            info = _MonitorInfo()
            info.cbSize = ctypes.sizeof(_MonitorInfo)
            if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                r = info.rcWork
                if r.right > r.left and r.bottom > r.top:
                    return r.left, r.top, r.right - r.left, r.bottom - r.top
        except Exception:  # noqa: BLE001 - fall back to the whole screen less a margin
            pass
    sw, sh = widget.winfo_screenwidth(), widget.winfo_screenheight()
    # Leave room for a taskbar / dock (bottom) and the macOS menu bar (top)
    top = theme.px(28) if sys.platform == "darwin" else 0
    return 0, top, sw, sh - top - theme.px(56)


def title_bar_height() -> int:
    """Height the window manager adds above a window (title bar and frame); Tk sizes only the inside."""
    if sys.platform == "win32":
        try:
            import ctypes

            m = ctypes.windll.user32.GetSystemMetrics
            h = m(4) + m(33) + m(92)  # SM_CYCAPTION + SM_CYSIZEFRAME + SM_CXPADDEDBORDER
            if h > 0:
                return h + m(33)  # and the frame along the bottom
        except Exception:  # noqa: BLE001
            pass
    return theme.px(40)


def max_window_size(window: tk.Misc, parent: tk.Misc | None = None) -> tuple[int, int]:
    """The largest inside size a window can have and still fit whole on the screen."""
    _, _, w, h = work_area(parent if parent is not None else window)
    return max(theme.px(200), w - theme.px(16)), max(theme.px(200), h - title_bar_height())


def center_on(window: tk.Toplevel, parent: tk.Misc) -> None:
    """Place ``window`` over ``parent``, never taller or wider than the screen's usable area, so its
    buttons are never under the taskbar or off screen. Content that doesn't fit scrolls (see ScrollArea)."""
    window.update_idletasks()
    max_w, max_h = max_window_size(window, parent)
    window.maxsize(max_w, max_h)
    w, h = window.winfo_reqwidth(), window.winfo_reqheight()
    try:  # a size the window was given (viewers) counts over what its content asks for
        size = window.wm_geometry().split("+")[0]
        gw, gh = (int(n) for n in size.split("x"))
        if gw > 1 and gh > 1:
            w, h = gw, gh
    except (tk.TclError, ValueError):
        pass
    w, h = min(w, max_w), min(h, max_h)
    try:
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        pw, ph = parent.winfo_width(), parent.winfo_height()
    except tk.TclError:
        px = py = 0
        pw, ph = window.winfo_screenwidth(), window.winfo_screenheight()
    ax, ay, aw, ah = work_area(parent)
    x = px + (pw - w) // 2
    y = py + (ph - h) // 3
    # Keep the whole window, title bar included, inside the usable area
    x = max(ax, min(x, ax + aw - w))
    y = max(ay, min(y, ay + ah - h - title_bar_height()))
    window.geometry(f"+{x}+{y}")  # the size stays the content's, capped by maxsize


class ScrollArea(ttk.Frame):
    """A frame whose content (``.inner``) scrolls up and down when the window is too short for it.

    It asks for the full height of its content, so a dialog is only as tall as it needs; when the
    window is capped at the screen height (``center_on``) the area shrinks and a scrollbar appears."""

    _SKIP = {"Text", "Treeview", "Listbox", "TCombobox", "Spinbox", "TSpinbox"}

    def __init__(self, parent: tk.Misc, inner: Callable[..., tk.Misc] | None = None, **inner_kw):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0, background=theme.color("bg"))
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.bar.grid(row=0, column=1, sticky="ns")
        self.bar.grid_remove()
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        self.inner = (inner or ttk.Frame)(self.canvas, **inner_kw)
        self._item = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda e: self._fit(), add="+")
        self.canvas.bind("<Configure>", lambda e: self._fit(), add="+")
        self.bind("<Enter>", lambda e: self._wheel(True), add="+")
        self.bind("<Leave>", lambda e: self._wheel(False), add="+")
        self.bind("<Destroy>", lambda e: self._wheel(False) if e.widget is self else None, add="+")

    def _fit(self) -> None:
        rw, rh = self.inner.winfo_reqwidth(), self.inner.winfo_reqheight()
        # Ask for the content's full size; the window decides how much of it is shown
        if self.canvas.winfo_reqwidth() != rw or self.canvas.winfo_reqheight() != rh:
            self.canvas.configure(width=rw, height=rh)
        self.canvas.itemconfigure(self._item, width=max(rw, self.canvas.winfo_width()))
        self.canvas.configure(scrollregion=(0, 0, max(rw, self.canvas.winfo_width()), rh))

    def _on_scroll(self, first: str, last: str) -> None:
        self.bar.set(first, last)
        if float(first) <= 0.0 and float(last) >= 1.0:
            self.bar.grid_remove()
        else:
            self.bar.grid()

    def _wheel(self, on: bool) -> None:
        try:
            if on:
                self.bind_all("<MouseWheel>", self._on_wheel)
                self.bind_all("<Button-4>", self._on_wheel)
                self.bind_all("<Button-5>", self._on_wheel)
            else:
                for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                    self.unbind_all(seq)
        except tk.TclError:
            pass

    def _on_wheel(self, event: tk.Event) -> None:
        w = event.widget
        if isinstance(w, str) or not hasattr(w, "winfo_class"):
            return
        try:
            # A list, text box or drop-down under the pointer scrolls itself
            if (w.winfo_class() in self._SKIP or (w.winfo_class() == "Canvas" and w is not self.canvas)
                    or w.winfo_toplevel() is not self.winfo_toplevel()):
                return
        except tk.TclError:
            return
        if self.canvas.yview() == (0.0, 1.0):
            return
        if getattr(event, "num", None) == 4:
            step = -1
        elif getattr(event, "num", None) == 5:
            step = 1
        elif sys.platform == "darwin":
            step = -event.delta
        else:
            step = -1 if event.delta > 0 else 1
            step *= max(1, abs(event.delta) // 120)
        self.canvas.yview_scroll(int(step) * 3 if sys.platform != "darwin" else int(step), "units")


def scroll_tab(notebook: ttk.Notebook, text: str, inner: Callable[..., tk.Misc] = Form, **inner_kw) -> Any:
    """Add a notebook tab whose content scrolls when the window is too short; returns the content frame."""
    area = ScrollArea(notebook, inner, **inner_kw)
    notebook.add(area, text=text)
    return area.inner
