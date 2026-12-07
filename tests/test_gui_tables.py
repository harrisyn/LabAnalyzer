"""Lists: sizing for the screen, delivery problems shown in the list, right-click actions."""

from __future__ import annotations

import pytest

from labsync.models import LabMessage, Observation, Report
from labsync.storage.db import Database


def _msg(specimen: str) -> LabMessage:
    r = Report()
    r.specimen.id = specimen
    r.observations = [Observation(code="GLU", value="5.5")]
    return LabMessage(device_id="dev1", protocol="astm", raw=b"raw", reports=[r])


def test_results_list_carries_the_delivery_error(tmp_path):
    db = Database(tmp_path / "x.db")
    ids = {}
    for spec in ("A", "B", "C"):
        _, stored = db.store_message(_msg(spec), lambda rep: ["d1"])
        ids[spec] = stored[0][0]
    out = {r["report_id"]: r["id"] for r in db.query("SELECT id, report_id FROM outbox")}
    db.mark_failed(out[ids["A"]], "HTTP 400: bad timestamp", 400)
    db.mark_retry(out[ids["B"]], "connection refused", 30)
    db.mark_sent(out[ids["C"]], 200)
    rows = {r["specimen_id"]: r for r in db.recent_reports()}
    assert rows["A"]["delivery_error"] == "HTTP 400: bad timestamp"
    assert rows["B"]["delivery_error"] == "connection refused"  # still retrying: say why
    assert rows["C"]["delivery_error"] is None
    assert db.failed_outbox_ids([ids["A"], ids["B"], ids["C"]]) == [out[ids["A"]]]
    assert db.failed_outbox_ids([]) == []
    assert db.failed_items()[0]["report_id"] == ids["A"]
    db.close()


def test_column_widths_fill_the_list_by_weight():
    from labsync.gui import theme
    from labsync.gui.common import column_widths

    theme._state.update(scale=1.0, text=1.0)
    spec = [("time", "Received", 150, 0), ("n", "Tests", 60, 0), ("error", "Error", 300, 1)]
    measure = lambda s: 7 * len(s)  # noqa: E731
    assert column_widths(spec, 400, measure) == [150, 65, 300]  # too narrow: base widths, scroll sideways
    assert column_widths(spec, 1000, measure) == [150, 65, 785]  # spare width all goes to the error
    theme._state.update(scale=1.5, text=1.15)  # a 150 % screen with Large text
    widths = column_widths(spec, 600, measure)
    assert widths[0] == round(150 * 1.5 * 1.15)
    spec2 = [("a", "A", 100, 0), ("b", "B", 100, 0)]
    theme._state.update(scale=1.0, text=1.0)
    assert column_widths(spec2, 500, measure) == [100, 400]  # no weights: the last column takes the rest


@pytest.fixture
def tk_root():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    yield root
    root.destroy()


def test_lists_follow_screen_scaling_and_text_size(tk_root):
    import tkinter.font as tkfont
    from tkinter import ttk

    from labsync.gui import theme
    from labsync.gui.common import make_tree

    tk_root.tk.call("tk", "scaling", 2.0)  # 150 %
    theme.apply(tk_root, "light", "normal")
    assert theme.scale() == pytest.approx(1.5)
    style = ttk.Style(tk_root)
    normal = int(style.lookup("Treeview", "rowheight"))
    if "SunValleyBodyFont" in tkfont.names(tk_root):  # sv-ttk's pixel font is scaled too (text boxes use it)
        assert tkfont.nametofont("SunValleyBodyFont", root=tk_root).cget("size") == -21
    theme.apply(tk_root, "light", "larger")
    assert int(style.lookup("Treeview", "rowheight")) > normal
    frame = ttk.Frame(tk_root)
    frame.pack(fill="both", expand=True)
    tree = make_tree(frame, [("a", "Received", 150, 0), ("err", "Error", 300, 1)])
    tk_root.geometry("1400x500")
    tk_root.update()
    # Aqua may keep its own scaling (Retina is handled by macOS), so compare with what the theme uses
    assert int(tree.column("a", "width")) == theme.list_px(150) >= round(150 * 1.3)
    assert int(tree.column("a", "width")) + int(tree.column("err", "width")) == tree.winfo_width()
    theme.apply(tk_root, "light", "normal")


def test_right_click_selects_the_row_and_builds_its_menu(tk_root, monkeypatch):
    from tkinter import ttk

    from labsync.gui import theme
    from labsync.gui.common import bind_context_menu, make_tree

    theme.apply(tk_root, "light", "normal")
    frame = ttk.Frame(tk_root)
    frame.pack(fill="both", expand=True)
    tree = make_tree(frame, [("a", "A", 100)])
    for i in range(3):
        tree.insert("", "end", iid=str(i), values=(f"row {i}",))
    tk_root.update()
    seen = []

    def build(menu, ids):
        seen.append(ids)
        menu.add_command(label="Send again")

    bind_context_menu(tree, build)
    x, y, w, h = tree.bbox("1")
    tree.selection_set("0")
    # build the menu without showing it (tk_popup would grab the pointer)
    import sys
    import tkinter as tk

    monkeypatch.setattr(tk.Menu, "tk_popup", lambda self, *a: None)
    tree.event_generate("<Button-2>" if sys.platform == "darwin" else "<Button-3>", x=x + 5, y=y + h // 2)
    assert tree.selection() == ("1",)
    assert seen == [("1",)]
