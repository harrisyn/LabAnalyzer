"""Read-only windows: result detail, imaging study detail and raw message viewer."""

from __future__ import annotations

import io
import tkinter as tk
from collections.abc import Callable
from datetime import datetime
from tkinter import filedialog, ttk
from typing import Any

from ..models import Report, escape_control
from . import theme
from .common import PAD, center_on, local_ts, make_tree

DELIVERY_WORDS = {"sent": "✓ Sent", "failed": "✕ Failed", "pending": "… Waiting", "sending": "… Sending"}
IMAGE_WORDS = {"done": "✓ Sent", "failed": "✕ Failed", "pending": "… Waiting", "sending": "… Sending",
               "held": "⚠ Waiting for order"}


def _raw_text_widget(parent: tk.Misc, raw: bytes) -> tk.Frame:
    frame = ttk.Frame(parent)
    bar = ttk.Frame(frame)
    bar.pack(fill="x", pady=(0, 4))
    mode = tk.StringVar(value="text")
    text = tk.Text(frame, wrap="none", font=("TkFixedFont", 10), height=20)
    ys = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
    xs = ttk.Scrollbar(frame, orient="horizontal", command=text.xview)
    text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)

    def render() -> None:
        text.configure(state="normal")
        text.delete("1.0", "end")
        if mode.get() == "hex":
            lines = []
            for i in range(0, len(raw), 16):
                chunk = raw[i : i + 16]
                hexpart = " ".join(f"{b:02X}" for b in chunk)
                asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
                lines.append(f"{i:08X}  {hexpart:<48}  {asc}")
            text.insert("1.0", "\n".join(lines))
        else:
            text.insert("1.0", escape_control(raw))
        text.configure(state="disabled")

    ttk.Radiobutton(bar, text="Text", value="text", variable=mode, command=render).pack(side="left")
    ttk.Radiobutton(bar, text="Hex", value="hex", variable=mode, command=render).pack(side="left", padx=PAD)

    def save() -> None:
        path = filedialog.asksaveasfilename(parent=frame, defaultextension=".bin",
                                            filetypes=[("Capture", "*.bin"), ("All files", "*")])
        if path:
            with open(path, "wb") as fh:
                fh.write(raw)

    ttk.Button(bar, text="Save capture…", command=save).pack(side="right")
    ttk.Label(bar, text=f"{len(raw)} bytes", style="Hint.TLabel").pack(side="right", padx=PAD)
    ys.pack(side="right", fill="y")
    xs.pack(side="bottom", fill="x")
    text.pack(fill="both", expand=True)
    render()
    return frame


def _window_look(window: tk.Toplevel) -> None:
    """Viewers aren't modal, but they still get their own edge so they never blend into the main window."""
    window.configure(background=theme.color("bg"), highlightthickness=1,
                     highlightbackground=theme.color("border"), highlightcolor=theme.color("accent"))
    theme.window_chrome(window)


class RawMessageWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, title: str, raw: bytes):
        super().__init__(parent)
        self.title(title)
        self.geometry("900x560")
        _raw_text_widget(self, raw).pack(fill="both", expand=True, padx=PAD, pady=PAD)
        _window_look(self)
        center_on(self, parent)


class ReportWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, report: Report, meta: dict[str, Any], raw: bytes,
                 delivery: list[Any], destinations: dict[str, str], on_resend: Callable[[str], None],
                 corrections: list[Any] | None = None, on_correct: Callable[[], None] | None = None):
        super().__init__(parent)
        self.title(f"Specimen {report.specimen.id or '—'}")
        self.geometry("980x640")
        self._images: list[Any] = []
        _window_look(self)
        top = ttk.Frame(self, padding=PAD)
        top.pack(fill="x")
        p, s = report.patient, report.specimen
        facts = [
            ("Specimen", s.id or "—"), ("Patient ID", p.id or "—"), ("Name", p.name.full or "—"),
            ("Birth date", p.birth_date or "—"), ("Sex", p.sex or "—"), ("Instrument", meta.get("device", "")),
            ("Received", local_ts(meta.get("received_at"))), ("Type", "QC" if report.is_qc else "Patient"),
        ]

        for i, (k, v) in enumerate(facts):
            ttk.Label(top, text=k, style="Hint.TLabel").grid(row=i // 4 * 2, column=i % 4, sticky="w", padx=(0, 24))
            ttk.Label(top, text=v, style="Value.TLabel").grid(row=i // 4 * 2 + 1, column=i % 4, sticky="w", padx=(0, 24))
        if report.revision:
            c = report.correction or {}
            ttk.Label(top, text=f"Corrected in LabSync{f' ({report.revision} times)' if report.revision > 1 else ''}: "
                                f"{local_ts(c.get('corrected_at'))} by {c.get('corrected_by', '?')}, "
                                f"{c.get('reason', '')}. History on the Corrections tab.",
                      style="Hint.TLabel").grid(row=4, column=0, columnspan=4, sticky="w", pady=(4, 0))

        if on_correct is not None:
            def correct() -> None:
                self.destroy()
                on_correct()

            ttk.Button(top, text="Correct…", command=correct).grid(row=0, column=4, rowspan=2, sticky="ne")
            top.columnconfigure(4, weight=1)

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=PAD, pady=(0, PAD))

        res = ttk.Frame(nb, padding=4)
        nb.add(res, text=f"Results ({len(report.observations)})")
        tree = make_tree(res, [("seq", "#", 40), ("code", "Test", 110), ("name", "Name", 140), ("value", "Value", 110),
                               ("units", "Units", 90), ("ref", "Reference", 110), ("flags", "Flags", 70),
                               ("status", "Status", 60), ("time", "Measured", 150), ("notes", "Notes", 200)])
        tree.tag_configure("abnormal", foreground="#b3261e")
        for i, o in enumerate(report.observations):
            tree.insert("", "end", iid=str(i), values=(
                o.sequence, o.code, o.name, o.value, o.units, o.reference_range, " ".join(o.flags), o.status,
                local_ts(o.observed_at), "; ".join(o.comments)), tags=("abnormal",) if o.abnormal else ())

        if report.attachments:
            att = ttk.Frame(nb, padding=4)
            nb.add(att, text=f"Images ({len(report.attachments)})")
            canvas = tk.Canvas(att, highlightthickness=0)
            canvas.pack(fill="both", expand=True)
            x = 8
            try:
                from PIL import Image, ImageTk

                for a in report.attachments:
                    try:
                        img = Image.open(io.BytesIO(a.data))
                        img.thumbnail((360, 360))
                        photo = ImageTk.PhotoImage(img)
                    except Exception:
                        continue
                    self._images.append(photo)
                    canvas.create_image(x, 24, image=photo, anchor="nw")
                    canvas.create_text(x, 6, text=a.name, anchor="nw")
                    x += photo.width() + 16
            except ImportError:
                ttk.Label(att, text="Install Pillow to view images.").pack()

        dl = ttk.Frame(nb, padding=4)
        nb.add(dl, text="Delivery")
        dtree = make_tree(dl, [("dest", "Destination", 200), ("status", "Status", 90), ("attempts", "Attempts", 70),
                               ("sent", "Sent", 150), ("code", "HTTP", 60), ("error", "Last error", 380)], height=6)
        for row in delivery:
            dtree.insert("", "end", values=(destinations.get(row["destination_id"], row["destination_id"]),
                                            DELIVERY_WORDS.get(row["status"], row["status"]) if row["status"] != "pending"
                                            or not row["last_error"] else "⚠ Retrying",
                                            row["attempts"], local_ts(row["sent_at"]), row["response_code"] or "",
                                            row["last_error"] or ""))
        bar = ttk.Frame(dl)
        bar.grid(row=2, column=0, sticky="w", pady=(PAD, 0))
        if destinations:
            v = tk.StringVar(value=next(iter(destinations.values())))
            ttk.Combobox(bar, textvariable=v, values=list(destinations.values()), state="readonly", width=30).pack(side="left")

            def resend() -> None:
                for did, name in destinations.items():
                    if name == v.get():
                        on_resend(did)
                        self.destroy()
                        return

            ttk.Button(bar, text="Send again", command=resend).pack(side="left", padx=PAD)

        if corrections:
            from .correction import history_lines

            hf = ttk.Frame(nb, padding=4)
            nb.add(hf, text=f"Corrections ({len(corrections)})")
            htree = make_tree(hf, [("rev", "#", 40), ("when", "When", 150), ("who", "By", 120),
                                   ("why", "Reason", 220, 100), ("what", "Changed", 420, 400)], height=6)
            for i, values in enumerate(history_lines(corrections)):
                htree.insert("", "end", iid=str(i), values=values)

        rawf = ttk.Frame(nb, padding=4)
        nb.add(rawf, text="Raw message")
        _raw_text_widget(rawf, raw).pack(fill="both", expand=True)
        if report.comments:
            cf = ttk.Frame(nb, padding=4)
            nb.add(cf, text="Comments")
            t = tk.Text(cf, wrap="word", height=10)
            t.insert("1.0", "\n".join(report.comments))
            t.configure(state="disabled")
            t.pack(fill="both", expand=True)
        center_on(self, parent)


class ImagingStudyWindow(tk.Toplevel):
    """What LabSync decoded from an imaging study's headers, and where its images went."""

    def __init__(self, parent: tk.Misc, study: dict[str, Any], destinations: dict[str, str], status_label: str,
                 device: str, on_retry: Callable[[], None] | None = None):
        super().__init__(parent)
        self.title(f"Accession {study.get('accession_number') or '—'}")
        self.geometry(f"{theme.px(1000)}x{theme.px(560)}")
        _window_look(self)
        top = ttk.Frame(self, padding=PAD)
        top.pack(fill="x")
        when = study.get("last_received")
        facts = [
            ("Accession", study.get("accession_number")), ("Patient ID", study.get("patient_id")),
            ("Name", study.get("patient_name")), ("Birth date", study.get("patient_birth_date")),
            ("Sex", study.get("patient_sex")), ("Modality", study.get("modalities") or study.get("modality")),
            ("Body part", study.get("body_part")), ("Study date", study.get("study_date")),
            ("Study", study.get("study_description")), ("Referring", study.get("referring_physician")),
            ("Device", device), ("Institution", study.get("institution")),
            ("Images", study.get("instances")),
            ("Received", datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M:%S") if when else ""),
            ("Sync status", status_label), ("Study UID", study.get("study_instance_uid")),
        ]
        for i, (k, v) in enumerate(facts):
            ttk.Label(top, text=k, style="Hint.TLabel").grid(row=i // 4 * 2, column=i % 4, sticky="w", padx=(0, 24))
            ttk.Label(top, text=str(v) if v not in (None, "") else "—", style="Value.TLabel",
                      wraplength=theme.px(220)).grid(row=i // 4 * 2 + 1, column=i % 4, sticky="nw", padx=(0, 24),
                                                     pady=(0, 8))
        if on_retry is not None:
            def retry() -> None:
                on_retry()
                self.destroy()

            ttk.Button(top, text="Retry delivery", command=retry).grid(row=0, column=4, rowspan=2, sticky="ne")
            top.columnconfigure(4, weight=1)
        dl = ttk.Frame(self, padding=(PAD, 0, PAD, PAD))
        dl.pack(fill="both", expand=True)
        dtree = make_tree(dl, [("dest", "Destination", 200), ("status", "Status", 160, 0), ("images", "Images", 70),
                               ("sent", "Last sent", 150), ("error", "Last error", 380, 600)], height=4)
        i = 0
        for dest_id, entry in sorted((study.get("destinations") or {}).items()):
            for state, n in sorted(entry["counts"].items()):
                done_at = entry.get("done_at") if state == "done" else None
                dtree.insert("", "end", iid=str(i), values=(
                    destinations.get(dest_id, dest_id), IMAGE_WORDS.get(state, state), n,
                    datetime.fromtimestamp(done_at).strftime("%Y-%m-%d %H:%M:%S") if done_at else "",
                    (entry.get("last_error") or "") if state != "done" else ""))
                i += 1
        if not i:
            dtree.insert("", "end", iid="none", values=("No destination", "– Not sent", study.get("instances"), "",
                                                        "No imaging destination was set up when these images "
                                                        "arrived."))
        center_on(self, parent)
