"""Dialogs never grow past the screen: their tabs scroll and Save / Cancel stay in view."""

from __future__ import annotations

import pytest


@pytest.fixture
def tk_root():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    yield root
    root.destroy()


def test_settings_dialog_fits_the_screen_and_keeps_its_buttons(tk_root):
    from tkinter import ttk

    from labsync.config import default_config
    from labsync.gui import theme
    from labsync.gui.common import ScrollArea, work_area
    from labsync.gui.dialogs import SettingsDialog

    tk_root.tk.call("tk", "scaling", 2.0)  # 150 %
    theme.apply(tk_root, "dark", "normal")
    cfg = default_config()
    # Both integrations on: the tallest the Integrations tab gets
    cfg["plugins"] = {"erpnext_healthcare": {"enabled": True}, "serenity": {"enabled": True}}
    dlg = SettingsDialog(tk_root, cfg, keyring_available=True)
    try:
        dlg.update()
        _, ay, _, ah = work_area(tk_root)
        nb = next(w for w in dlg.body.winfo_children() if isinstance(w, ttk.Notebook))
        nb.select(2)
        dlg.update()
        tab = nb.nametowidget(nb.select())
        assert isinstance(tab, ScrollArea)
        tall = tab.inner.winfo_reqheight()
        if tall < ah:
            pytest.skip("screen too tall to need scrolling")
        assert dlg.winfo_height() <= dlg.maxsize()[1] <= ah
        # The buttons sit inside the window, not cut off below it
        save = dlg.buttons.winfo_children()[-1]
        assert save.winfo_ismapped()
        assert save.winfo_y() + dlg.buttons.winfo_y() + save.winfo_height() <= dlg.winfo_height()
        # The tab scrolls to show the rest
        assert tab.bar.winfo_ismapped()
        tab.canvas.yview_moveto(1.0)
        assert tab.canvas.yview()[1] == pytest.approx(1.0)
    finally:
        dlg.destroy()


def test_short_dialog_keeps_its_natural_size(tk_root):
    from labsync.gui import theme
    from labsync.gui.simulation import ConfirmSimulation

    theme.apply(tk_root, "light", "normal")
    dlg = ConfirmSimulation(tk_root)
    try:
        dlg.update()
        assert abs(dlg.winfo_height() - dlg.winfo_reqheight()) <= 2
    finally:
        dlg.destroy()
