"""Lab results into ERPNext Healthcare Lab Tests, through Frappe's REST API.

How a result is delivered:

1. Find the Lab Test(s) for the sample: a Lab Test whose name is the barcode, or whose sample field
   (``sample``, the Sample Collection, unless the site uses a custom field) is the barcode. ERPNext puts
   every test from one patient's sample in the same Sample Collection, so one barcode can match several
   Lab Tests; all of them are filled. Optionally, with no sample match, the patient's draft Lab Tests.
2. Match each analyzer result to a result row (``normal_test_items``): through the code map first, then
   by the analyzer's code or test name against the row's test or event name, or the Lab Test Template's
   ``lab_test_code`` for a single-row template. Matching ignores case, spaces and punctuation.
3. Save each changed draft with a PUT of the whole result table (Frappe replaces child tables with what
   is sent) and the ``modified`` stamp it was read with, so a technician's edit in between is never
   overwritten: ERPNext answers TimestampMismatchError and the next try reads the Lab Test again.

Repeats are harmless: a result already in the Lab Test is not written again, and a submitted Lab Test
that already holds the same values counts as delivered. A refused key, a wrong address, 5xx answers and
a sample whose Lab Test is not created yet keep the result queued; a result that can never fit (no
matching row, the Lab Test already submitted with other values) is parked with the reason.

Dates go as Frappe stores them: ``YYYY-MM-DD`` in this computer's local time, no offset.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any
from urllib.parse import quote

import aiohttp

from ...models import Observation, Report
from ...outbound.formats import local_naive_ts
from ...outbound.senders import DeliveryError, HttpSender
from .api import NAME, check_url, exc_type, is_configured, norm, parse_code_map, server_message

DOCTYPE = "Lab Test"
FLAG_PREFIX = "Flag:"


class ErpnextHealthcareSender(HttpSender):
    def __init__(self, dest: dict[str, Any], settings: dict[str, Any]):
        try:
            base = check_url(settings.get("url", ""))
        except ValueError:
            base = ""
        key, secret = settings.get("api_key", ""), settings.get("api_secret", "")
        super().__init__({
            **dest,
            "url": base,
            "verify_tls": True,
            "ca_bundle": settings.get("ca_bundle", ""),
            "headers": {},
            # Frappe token auth: "Authorization: token <api key>:<api secret>"
            "auth": {"method": "api_key", "header": "Authorization", "api_key": f"token {key}:{secret}"},
        })
        self.settings = settings
        self.base = base
        self._ready = bool(base and settings.get("enabled", True) and is_configured(settings))
        self.sample_field = (settings.get("sample_field") or "sample").strip()
        self._template_codes: dict[str, str] = {}  # Lab Test Template name -> lab_test_code

    # ------------------------------------------------------------------ HTTP

    async def _call(self, method: str, path: str, params: dict[str, Any] | None = None,
                    body: dict[str, Any] | None = None, missing_ok: bool = False) -> Any:
        session = await self._get_session()
        headers = await self._headers(session, {"Content-Type": "application/json"} if body is not None else None)
        url = f"{self.base}{path}"
        try:
            async with session.request(method, url, params=params, headers=headers, ssl=self._ssl,
                                       data=json.dumps(body, default=str) if body is not None else None) as resp:
                text = await resp.text()
                status = resp.status
        except aiohttp.ClientSSLError as exc:
            raise DeliveryError(f"TLS error talking to {NAME}: {exc}", retryable=True) from exc
        except (TimeoutError, aiohttp.ClientError) as exc:
            raise DeliveryError(f"connection error: {exc.__class__.__name__}: {exc}", retryable=True) from exc
        if 200 <= status < 300:
            try:
                return json.loads(text)
            except ValueError:
                raise DeliveryError(f"{NAME} answered with something that is not its API (check the address "
                                    f"{self.base})", retryable=True, status=status) from None
        kind, msg = exc_type(text), server_message(text)
        if status == 404 and missing_ok and kind == "DoesNotExistError":
            return None
        if status in (401, 403):
            raise DeliveryError(f"{NAME} refused the API key/secret, or that user may not read and write Lab Tests"
                                f" (HTTP {status}{': ' + msg if msg else ''}); results are kept until it is fixed",
                                retryable=True, status=status)
        if status == 404:
            raise DeliveryError(f"{NAME} answered 404 for {path} ({msg or 'not found'}): check the address and that "
                                "the Healthcare app is installed", retryable=True, status=status)
        if kind == "TimestampMismatchError":
            raise DeliveryError(f"the Lab Test changed in {NAME} while LabSync was writing; trying again",
                                retryable=True, status=status, halt=False)
        if status >= 500 or status in (408, 409, 423, 425, 429):
            raise DeliveryError(f"{NAME} HTTP {status}: {msg}", retryable=True, status=status)
        raise DeliveryError(f"{NAME} refused the result (HTTP {status}{', ' + kind if kind else ''}): {msg}",
                            retryable=False, status=status)

    async def _list(self, filters: list, or_filters: list | None = None, limit: int = 20) -> list[dict[str, Any]]:
        params = {"fields": json.dumps(["name", "docstatus", "modified"]), "filters": json.dumps(filters),
                  "order_by": "creation desc", "limit_page_length": str(limit)}
        if or_filters:
            params["or_filters"] = json.dumps(or_filters)
        data = await self._call("GET", f"/api/resource/{quote(DOCTYPE)}", params=params)
        return list((data or {}).get("data") or [])

    async def _get(self, name: str) -> dict[str, Any] | None:
        data = await self._call("GET", f"/api/resource/{quote(DOCTYPE)}/{quote(name, safe='')}", missing_ok=True)
        return (data or {}).get("data") if data else None

    async def _template_code(self, template: str) -> str:
        if template not in self._template_codes:
            data = await self._call("GET", f"/api/resource/{quote('Lab Test Template')}/{quote(template, safe='')}",
                                    missing_ok=True)
            self._template_codes[template] = str(((data or {}).get("data") or {}).get("lab_test_code") or "")
        return self._template_codes[template]

    # ------------------------------------------------------------------ matching

    async def _find(self, report: Report) -> list[dict[str, Any]]:
        sid = report.specimen.id.strip()
        rows: list[dict[str, Any]] = []
        if sid:
            rows = await self._list([["docstatus", "<", 2]], [["name", "=", sid], [self.sample_field, "=", sid]])
        if not rows and self.settings.get("match_patient") and report.patient.id:
            rows = await self._list([["docstatus", "=", 0], ["patient", "=", report.patient.id.strip()]])
        docs = []
        for row in rows:
            doc = await self._get(row["name"])
            if doc:
                docs.append(doc)
        return docs

    async def _row_keys(self, doc: dict[str, Any]) -> list[tuple[dict[str, Any], set[str]]]:
        items = [r for r in doc.get("normal_test_items") or []
                 if not (r.get("require_result_value") == 0 and r.get("allow_blank") == 1)]  # group headings
        per_template: dict[str, int] = {}
        for r in items:
            per_template[r.get("template") or ""] = per_template.get(r.get("template") or "", 0) + 1
        out = []
        for r in items:
            keys = {norm(r.get("lab_test_event") or r.get("lab_test_name"))} - {""}
            tpl = r.get("template") or ""
            if tpl and per_template[tpl] == 1:
                code = await self._template_code(tpl)
                if code:
                    keys.add(norm(code))
            out.append((r, keys))
        return out

    @staticmethod
    def _candidates(obs: Observation, code_map: dict[str, str]) -> list[str]:
        keys = []
        for c in (obs.code, obs.raw_code):
            if c and norm(c) in code_map:
                keys.append(norm(code_map[norm(c)]))
        keys += [norm(obs.code), norm(obs.raw_code), norm(obs.name)]
        seen: list[str] = []
        for k in keys:
            if k and k not in seen:
                seen.append(k)
        return seen

    def _match(self, obs_list: list[Observation], indexed: list[tuple[dict, list]], code_map: dict[str, str]):
        """[(observation, [(doc, row)])] for the results that found rows, and the codes that found none."""
        matched, unmatched = [], []
        for obs in obs_list:
            hits = []
            for key in self._candidates(obs, code_map):
                hits = [(doc, row) for doc, rows in indexed for row, keys in rows if key in keys]
                if hits:
                    break
            if hits:
                matched.append((obs, hits))
            else:
                unmatched.append(obs.code or obs.name)
        return matched, unmatched

    # ------------------------------------------------------------------ sending

    def _waited_too_long(self, ctx: dict[str, Any]) -> bool:
        hours = float(self.settings.get("wait_for_order_hours", 24) or 0)
        try:
            received = datetime.fromisoformat(str(ctx.get("received_at") or "").replace("Z", "+00:00"))
        except ValueError:
            return False
        if received.tzinfo is None:
            received = received.astimezone()
        return time.time() - received.timestamp() > hours * 3600

    async def send(self, report: Report, ctx: dict[str, Any]) -> tuple[int | None, str]:
        if not self._ready:
            raise DeliveryError(f"{NAME} is not set up yet (Settings > Integrations: address, API key and secret)",
                                retryable=True)
        try:
            code_map = parse_code_map(self.settings.get("code_map", ""))
        except ValueError as exc:
            raise DeliveryError(f"{NAME} {exc} (Settings > Integrations)", retryable=True) from exc
        if not report.specimen.id.strip() and not (self.settings.get("match_patient") and report.patient.id):
            raise DeliveryError("no sample ID: ERPNext Lab Tests are found by the sample barcode", retryable=False)
        results = [o for o in report.observations if str(o.value or "").strip()]
        if not results:
            raise DeliveryError("no result values to write", retryable=False)

        docs = await self._find(report)
        what = report.specimen.id or f"patient {report.patient.id}"
        if not docs:
            if self._waited_too_long(ctx):
                raise DeliveryError(f"no Lab Test in {NAME} for {what} (gave up waiting for it to be created)",
                                    retryable=False)
            raise DeliveryError(f"no Lab Test in {NAME} for {what} yet; will look again", retryable=True, halt=False)

        drafts = [d for d in docs if d.get("docstatus") == 0]
        target = drafts or docs  # all submitted: only check whether they already hold these results
        indexed = [(d, await self._row_keys(d)) for d in target]
        matched, unmatched = self._match(results, indexed, code_map)
        if not matched:
            names = sorted({r.get("lab_test_event") or r.get("lab_test_name") or "?" for _, rows in indexed
                            for r, _ in rows})
            raise DeliveryError(
                f"none of the results ({', '.join(unmatched[:10])}) match a row of Lab Test "
                f"{', '.join(d['name'] for d in target)} (rows: {', '.join(names[:15]) or 'none'}); add them to the "
                f"{NAME} code map, then send again", retryable=False)

        if not drafts:
            differ = [d["name"] for obs, hits in matched for d, row in hits
                      if str(row.get("result_value") or "").strip() != str(obs.value).strip()]
            if differ:
                raise DeliveryError(f"Lab Test {', '.join(sorted(set(differ)))} is already submitted in {NAME} with "
                                    "other values; cancel and amend it there to take these results", retryable=False)
            return None, f"already in {NAME}: {', '.join(d['name'] for d in docs)}"

        changed: dict[str, dict[str, Any]] = {}
        overwrite = bool(self.settings.get("overwrite", True))
        for obs, hits in matched:
            value = str(obs.value).strip()
            for doc, row in hits:
                current = str(row.get("result_value") or "").strip()
                if current and current != value and not overwrite:
                    continue  # someone entered another value; leave the row (and its comment) alone
                if current != value:
                    row["result_value"] = value
                    changed[doc["name"]] = doc
                # The analyzer's flags go in the row comment, unless someone wrote their own comment there
                comment = str(row.get("lab_test_comment") or "")
                flags = [f for f in obs.flags if f and f.upper() != "N"]
                want = f"{FLAG_PREFIX} {' '.join(flags)}"[:140] if obs.abnormal else ""
                if (not comment or comment.startswith(FLAG_PREFIX)) and comment != want:
                    row["lab_test_comment"] = want
                    changed[doc["name"]] = doc
        day = self._result_date(report)
        saved, submitted = [], []
        for doc in drafts:
            submit = bool(self.settings.get("submit")) and self._complete(doc)
            if doc["name"] not in changed and not submit:
                continue
            body: dict[str, Any] = {"modified": doc.get("modified"), "normal_test_items": doc.get("normal_test_items")}
            if day:
                body["result_date"] = day
            if submit:
                body["docstatus"] = 1
            await self._call("PUT", f"/api/resource/{quote(DOCTYPE)}/{quote(doc['name'], safe='')}", body=body)
            (submitted if submit else saved).append(doc["name"])
        parts = []
        if saved:
            parts.append(f"saved {', '.join(saved)}")
        if submitted:
            parts.append(f"submitted {', '.join(submitted)}")
        if not parts:
            parts.append(f"already in {', '.join(d['name'] for d in drafts)}")
        note = f"{NAME}: {'; '.join(parts)} ({len(matched)} result{'s' if len(matched) != 1 else ''})"
        if unmatched:
            note += f"; no row for {', '.join(unmatched[:10])}"
        return 200, note

    @staticmethod
    def _complete(doc: dict[str, Any]) -> bool:
        for table in ("normal_test_items", "descriptive_test_items"):
            for r in doc.get(table) or []:
                if r.get("require_result_value") and not r.get("allow_blank") and not str(r.get("result_value") or
                                                                                           "").strip():
                    return False
        return True

    @staticmethod
    def _result_date(report: Report) -> str:
        times = [o.observed_at for o in report.observations if o.observed_at]
        ts = local_naive_ts(max(times)) if times else ""
        return ts[:10] if ts else datetime.now().date().isoformat()

    async def test(self) -> str:
        if not self._ready:
            raise DeliveryError(f"{NAME} is not set up yet (Settings > Integrations: address, API key and secret)")
        who = await self._call("GET", "/api/method/frappe.auth.get_logged_user")
        await self._list([["docstatus", "<", 2]], limit=1)
        return f"connected as {(who or {}).get('message', '?')}; Lab Tests readable"
