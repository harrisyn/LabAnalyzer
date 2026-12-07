"""Settings > Integrations panel for the ERPNext Healthcare plugin."""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any

from ...gui.common import Form
from .api import check_url, parse_code_map


class ErpnextPanel(Form):
    def __init__(self, parent: tk.Misc, settings: dict[str, Any]):
        super().__init__(parent)
        self.settings = dict(settings)
        self.v_url = tk.StringVar(value=settings.get("url", ""))
        self.add("Site address", ttk.Entry(self, textvariable=self.v_url),
                 hint="The ERPNext site, e.g. https://erp.example.org")
        self.v_key = tk.StringVar(value=settings.get("api_key", ""))
        self.add("API key", ttk.Entry(self, textvariable=self.v_key))
        self.v_secret = tk.StringVar(value=settings.get("api_secret", ""))
        self.add("API secret", ttk.Entry(self, textvariable=self.v_secret, show="•"),
                 hint="In ERPNext open the user LabSync acts as (one allowed to read and write Lab Tests), "
                      "then Settings > API Access > Generate Keys. Both are kept in the credential store.")
        self.v_field = tk.StringVar(value=settings.get("sample_field", "sample"))
        self.add("Barcode field", ttk.Entry(self, textvariable=self.v_field),
                 hint="Lab Test field that holds the sample barcode: 'sample' (the Sample Collection) unless your "
                      "site uses a custom field. A barcode equal to the Lab Test's own name also matches.")
        self.v_patient = tk.BooleanVar(value=bool(settings.get("match_patient")))
        self.add("", ttk.Checkbutton(self, variable=self.v_patient,
                                     text="No barcode match: use the patient's draft Lab Tests"))
        self.v_overwrite = tk.BooleanVar(value=bool(settings.get("overwrite", True)))
        self.add("", ttk.Checkbutton(self, variable=self.v_overwrite,
                                     text="Replace a value already in a draft Lab Test (analyzer reruns)"))
        self.v_submit = tk.BooleanVar(value=bool(settings.get("submit")))
        self.add("", ttk.Checkbutton(self, variable=self.v_submit,
                                     text="Submit the Lab Test once every result is in (skip review in ERPNext)"))
        self.t_map = tk.Text(self, height=6, width=48, wrap="none")
        self.t_map.insert("1.0", settings.get("code_map", ""))
        self.add("Code map", self.t_map,
                 hint="One per line: ANALYZER CODE = ERPNext test or event name, e.g. WBC = White Blood Cell Count. "
                      "Codes that already equal the row name or the template's Lab Test Code need no line.")
        self.v_ca = tk.StringVar(value=settings.get("ca_bundle", ""))
        self.add("Extra CA file", ttk.Entry(self, textvariable=self.v_ca),
                 hint="Optional PEM file when a proxy inspects HTTPS traffic.")

    def collect(self) -> dict[str, Any]:
        s = dict(self.settings)
        url = self.v_url.get().strip()
        code_map = self.t_map.get("1.0", "end").strip()
        parse_code_map(code_map)  # raises ValueError with the bad line
        s.update(
            url=check_url(url) if url else "",
            api_key=self.v_key.get().strip(),
            api_secret=self.v_secret.get().strip(),
            sample_field=self.v_field.get().strip() or "sample",
            match_patient=bool(self.v_patient.get()),
            overwrite=bool(self.v_overwrite.get()),
            submit=bool(self.v_submit.get()),
            code_map=code_map,
            ca_bundle=self.v_ca.get().strip(),
        )
        return s
