"""Correct a stored result: the patient or specimen it belongs to, or a value, entered wrongly on the instrument."""

from __future__ import annotations

import getpass
import json
import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox, ttk
from typing import Any

from ..models import Report
from . import theme
from .common import PAD, local_ts, make_tree
from .dialogs import _Dialog

SEXES = ["", "M", "F", "O", "U"]


def default_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return ""


class CorrectReportDialog(_Dialog):
    """Edit the patient, specimen and values of one result, with a required reason and name.

    ``on_save(changes)`` stores the correction (``Database.correct_report`` keyword arguments) and returns
    its summary; a ``ValueError`` it raises is shown and the dialog stays open. The list of results is a
    fixed number of rows that scrolls, so the dialog stays the same height for a 3-test or a 40-test panel."""

    def __init__(self, parent: tk.Misc, report: Report, meta: dict[str, Any], delivered_to: list[str],
                 on_save: Callable[[dict[str, Any]], dict[str, Any]], corrected_by: str = "",
                 simulating: bool = False):
        super().__init__(parent, ("SIMULATED (test data) · " if simulating else "") + "Correct result")
        self.report = report
        self.on_save = on_save
        self.saved: dict[str, Any] | None = None
        self._edits: dict[int, dict[str, str]] = {}
        self._current: int | None = None
        p, s = report.patient, report.specimen

        intro = (f"{meta.get('device', '')} · received {local_ts(meta.get('received_at'))}"
                 + (f" · corrected {report.revision} time{'s' if report.revision > 1 else ''} before"
                    if report.revision else "")
                 + ". The message as the instrument sent it is kept unchanged, and so are the old values, in the "
                   "result's history.")
        ttk.Label(self.body, text=intro, style="Hint.TLabel", wraplength=theme.px(660), justify="left").pack(
            anchor="w", pady=(0, PAD))

        # Two fields per row: the dialog has to fit a 768-pixel-high laptop screen, also at 125-150 %
        ids = ttk.Frame(self.body)
        ids.pack(fill="x")
        ids.columnconfigure(1, weight=1)
        ids.columnconfigure(3, weight=1)
        self.v_specimen = tk.StringVar(value=s.id)
        self.v_pid = tk.StringVar(value=p.id)
        self.v_family = tk.StringVar(value=p.name.family)
        self.v_given = tk.StringVar(value=p.name.given)
        self.v_dob = tk.StringVar(value=p.birth_date)
        self.v_sex = tk.StringVar(value=p.sex)
        fields = [("Specimen ID", ttk.Entry(ids, textvariable=self.v_specimen, width=22)),
                  ("Patient ID", ttk.Entry(ids, textvariable=self.v_pid, width=22)),
                  ("Family name", ttk.Entry(ids, textvariable=self.v_family, width=22)),
                  ("Given name", ttk.Entry(ids, textvariable=self.v_given, width=22)),
                  ("Birth date", ttk.Entry(ids, textvariable=self.v_dob, width=12)),
                  ("Sex", ttk.Combobox(ids, textvariable=self.v_sex, values=SEXES, state="readonly", width=4))]
        for n, (label, widget) in enumerate(fields):
            row, col = divmod(n, 2)
            ttk.Label(ids, text=label).grid(row=row, column=col * 2, sticky="w", padx=(PAD * 2 if col else 0, PAD),
                                            pady=2)
            widget.grid(row=row, column=col * 2 + 1, sticky="ew" if n < 4 else "w", pady=2)
        hint = "Birth date as YYYY-MM-DD. The specimen ID is the barcode the receiving system finds the order by."
        if p.name.middle:
            hint += f" The middle name ({p.name.middle}) is kept."
        ttk.Label(ids, text=hint, style="Hint.TLabel", wraplength=theme.px(660), justify="left").grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(2, 0))

        ttk.Label(self.body, text=f"Results ({len(report.observations)})", style="Section.TLabel").pack(
            anchor="w", pady=(PAD, 2))
        holder = ttk.Frame(self.body)
        holder.pack(fill="x")
        self.tree = make_tree(holder, [("code", "Test", 90), ("name", "Name", 130), ("value", "Value", 100),
                                       ("units", "Units", 80), ("flags", "Flags", 60), ("was", "Was", 160, 100)],
                              height=min(5, max(3, len(report.observations))), selectmode="browse")
        self.tree.tag_configure("edited", foreground="#b25e00")
        for i, o in enumerate(report.observations):
            self.tree.insert("", "end", iid=str(i), values=(o.code, o.name, o.value, o.units, " ".join(o.flags), ""))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._select())

        edit = ttk.Frame(self.body)
        edit.pack(fill="x", pady=(4, 0))
        self.v_value, self.v_units, self.v_flags = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self._entries = []
        for label, var, width in (("Value", self.v_value, 14), ("Units", self.v_units, 10), ("Flags", self.v_flags, 8)):
            ttk.Label(edit, text=label).pack(side="left", padx=(0, 4))
            e = ttk.Entry(edit, textvariable=var, width=width, state="disabled")
            e.pack(side="left", padx=(0, PAD * 2))
            self._entries.append(e)
        for var in (self.v_value, self.v_units, self.v_flags):
            var.trace_add("write", lambda *a: self._store())
        self.l_pick = ttk.Label(edit, text="Select a result to change it", style="Hint.TLabel")
        self.l_pick.pack(side="left")

        why = ttk.Frame(self.body)
        why.pack(fill="x", pady=(PAD, 0))
        why.columnconfigure(1, weight=1)
        self.v_reason = tk.StringVar()
        self.v_by = tk.StringVar(value=corrected_by or default_user())
        ttk.Label(why, text="Reason").grid(row=0, column=0, sticky="w", padx=(0, PAD))
        reason = ttk.Entry(why, textvariable=self.v_reason, width=36)
        reason.grid(row=0, column=1, sticky="ew")
        ttk.Label(why, text="By").grid(row=0, column=2, sticky="w", padx=(PAD * 2, PAD))
        ttk.Entry(why, textvariable=self.v_by, width=16).grid(row=0, column=3, sticky="w")

        if delivered_to:
            note = (f"Already sent to {', '.join(delivered_to)}. Saving sends the correction there too, marked as a "
                    "correction of the earlier result. A system that doesn't handle corrections keeps the earlier "
                    "one as well: remove it there by hand.")
        else:
            note = "Not delivered anywhere yet: the corrected result is what will be sent."
        ttk.Label(self.body, text="Both required: why it was wrong (wrong barcode scanned, another patient's "
                                  "sample…) and who is correcting it. " + note,
                  style="Hint.TLabel", wraplength=theme.px(660), justify="left").pack(anchor="w", pady=(PAD, 0))

        self.finish_layout("Save correction")
        reason.focus_set()

    # ------------------------------------------------------------------ results list
    def _select(self) -> None:
        sel = self.tree.selection()
        self._current = None  # no stores while the fields are filled in
        if not sel:
            for e in self._entries:
                e.configure(state="disabled")
            return
        i = int(sel[0])
        o = self.report.observations[i]
        cur = self._edits.get(i, {})
        self.v_value.set(cur.get("value", o.value))
        self.v_units.set(cur.get("units", o.units))
        self.v_flags.set(cur.get("flags", " ".join(o.flags)))
        for e in self._entries:
            e.configure(state="normal")
        self.l_pick.configure(text=f"{o.code}{' · ' + o.name if o.name else ''}")
        self._current = i

    def _store(self) -> None:
        i = self._current
        if i is None:
            return
        o = self.report.observations[i]
        new = {"value": self.v_value.get().strip(), "units": self.v_units.get().strip(),
               "flags": " ".join(self.v_flags.get().replace(",", " ").split())}
        old = {"value": o.value, "units": o.units, "flags": " ".join(o.flags)}
        diff = {k: v for k, v in new.items() if v != old[k]}
        if diff:
            self._edits[i] = diff
        else:
            self._edits.pop(i, None)
        was = ", ".join(f"{old[k] or '(empty)'}" if k == "value" else f"{k} {old[k] or '(empty)'}" for k in diff)
        self.tree.item(str(i), values=(o.code, o.name, new["value"], new["units"], new["flags"], was),
                       tags=("edited",) if diff else ())

    # ------------------------------------------------------------------ save
    def collect(self) -> dict[str, Any]:
        p = self.report.patient
        patient = {"id": self.v_pid.get(), "family": self.v_family.get(), "given": self.v_given.get(),
                   "birth_date": self.v_dob.get(), "sex": self.v_sex.get()}
        current = {"id": p.id, "family": p.name.family, "given": p.name.given, "birth_date": p.birth_date,
                   "sex": p.sex}
        patient = {k: v.strip() for k, v in patient.items() if v.strip() != (current[k] or "")}
        specimen = self.v_specimen.get().strip()
        changes: dict[str, Any] = {
            "reason": self.v_reason.get().strip(),
            "corrected_by": self.v_by.get().strip(),
            "specimen_id": specimen if specimen != self.report.specimen.id else None,
            "patient": patient or None,
            "observations": {i: dict(e) for i, e in self._edits.items()} or None,
        }
        if changes["specimen_id"] is None and not patient and not self._edits:
            raise ValueError("Nothing was changed.")
        if not changes["reason"]:
            raise ValueError("Give the reason for the correction.")
        if not changes["corrected_by"]:
            raise ValueError("Say who is making the correction.")
        return changes

    def _ok(self) -> None:
        try:
            changes = self.collect()
            self.saved = self.on_save(changes)
        except ValueError as exc:
            messagebox.showerror("Correct result", str(exc).rstrip(".").capitalize() + ".", parent=self)
            return
        self.result = changes
        self.destroy()


def history_lines(rows: list[Any]) -> list[tuple[str, ...]]:
    """Rows of a result's correction history for a list: (revision, when, who, reason, what changed)."""
    out = []
    for r in rows:
        try:
            changes = json.loads(r["changes"] or "[]")
        except ValueError:
            changes = []
        what = "; ".join(f"{c.get('field')}: {c.get('old') or '(empty)'} to {c.get('new') or '(empty)'}"
                         for c in changes)
        out.append((str(r["revision"]), local_ts(r["corrected_at"]), r["corrected_by"], r["reason"], what))
    return out
