"""ERPNext Healthcare plugin: write analyzer results into Lab Tests in ERPNext.

For the Frappe "healthcare" app (Marley Health) on ERPNext / Frappe. When turned on it adds an
"ERPNext Healthcare" destination for lab results. LabSync finds the draft Lab Test(s) for each
sample, fills the result rows (``normal_test_items``) that match the analyzer's test codes, and
saves them; submitting is optional, since most labs approve results in ERPNext.

Settings: the site address, an API key and secret (of an ERPNext user allowed to read and write
Lab Tests; both kept in the credential store), how a sample barcode is matched, and the code map
from analyzer test codes to ERPNext result rows. See ``sender`` for the details.
"""

from __future__ import annotations

from typing import Any

from .. import Plugin
from .api import NAME, check_url, is_configured

LAB_TYPE = "erpnext_healthcare"


class ErpnextHealthcarePlugin(Plugin):
    id = "erpnext_healthcare"
    name = NAME
    summary = ("Fill in Lab Test results in ERPNext Healthcare (Frappe healthcare app / Marley Health) "
               "with an API key and secret.")
    lab_destination_types = {LAB_TYPE: NAME}
    secret_fields = ("api_key", "api_secret")

    def defaults(self) -> dict[str, Any]:
        return {
            "url": "",  # the site, e.g. https://erp.example.org (no /api)
            "api_key": "",  # kept in the OS credential store
            "api_secret": "",  # kept in the OS credential store
            "ca_bundle": "",  # optional CA bundle for HTTPS-inspecting proxies
            # Lab Test field holding the sample barcode: "sample" (the Sample Collection), or a custom field
            "sample_field": "sample",
            "match_patient": False,  # no sample match: use the patient's draft Lab Tests
            "code_map": "",  # one "ANALYZER CODE = ERPNext test or event name" per line
            "overwrite": True,  # replace a value already in a draft Lab Test (a rerun on the analyzer)
            "submit": False,  # submit the Lab Test once every required row has a value
            "wait_for_order_hours": 24,  # keep retrying a sample with no Lab Test yet for this long
        }

    def configured(self, settings: dict[str, Any]) -> bool:
        return is_configured(settings)

    def validate(self, settings: dict[str, Any]) -> list[str]:
        if not settings.get("enabled"):
            return []
        problems = []
        try:
            check_url(settings.get("url", ""))
        except ValueError as exc:
            problems.append(f"{NAME}: {exc} (Settings > Integrations)")
        if not (settings.get("api_key") and settings.get("api_secret")):
            problems.append(f"{NAME}: enter the API key and secret of the ERPNext user LabSync acts as "
                            "(Settings > Integrations)")
        return problems

    def new_lab_destination(self, dest_type: str) -> dict[str, Any]:
        return {"name": NAME, "timeout": 30}

    def make_sender(self, dest: dict[str, Any], settings: dict[str, Any]):
        from .sender import ErpnextHealthcareSender

        return ErpnextHealthcareSender(dest, settings)

    def describe_destination(self, dest: dict[str, Any], settings: dict[str, Any]) -> str:
        url = (settings.get("url") or "").split("://", 1)[-1]
        return f"{NAME} ({url})" if url else NAME

    def settings_panel(self, parent, settings: dict[str, Any]):
        from .gui import ErpnextPanel

        return ErpnextPanel(parent, settings)
