"""ERPNext Healthcare plugin against a fake Frappe site that behaves like the healthcare app's REST API."""

from __future__ import annotations

import copy
import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from dicom_helpers import free_port  # also sets LABSYNC_ALLOW_HTTP
from labsync import plugins
from labsync.config import default_config, new_destination, validate
from labsync.models import LabMessage, Observation, Patient, Report, Specimen
from labsync.outbound.dispatcher import DestinationWorker
from labsync.outbound.senders import DeliveryError, make_sender
from labsync.plugins.erpnext.api import parse_code_map, server_message
from labsync.storage.db import Database

KEY, SECRET = "k1", "s1"


def _row(name, event="", value="", template="CBC", required=1, allow_blank=0, rid=None):
    return {"name": rid or f"row-{name or event}", "lab_test_name": name, "lab_test_event": event,
            "result_value": value, "template": template, "require_result_value": required,
            "allow_blank": allow_blank, "lab_test_uom": "g/dL", "normal_range": "12-16", "lab_test_comment": ""}


class FakeFrappe:
    """Lab Tests keyed by name; PUT replaces child tables, checks ``modified`` and submits on docstatus 1."""

    def __init__(self):
        self.port = free_port()
        self.docs: dict[str, dict] = {}
        self.templates = {"GLU": {"name": "GLU", "lab_test_code": "GLU-01"}}
        self.puts: list[dict] = []
        self.fail_next: list[tuple[int, dict]] = []
        self.edit_before_put = None  # simulate a technician saving in between
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), self._handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def add(self, name, rows, sample="HLC-SC-2026-00001", docstatus=0, patient="PAT-1"):
        self.docs[name] = {"name": name, "docstatus": docstatus, "modified": "2026-12-07 10:00:00.000001",
                           "sample": sample, "patient": patient, "normal_test_items": rows,
                           "descriptive_test_items": [], "creation": f"2026-12-07 10:00:0{len(self.docs)}"}

    def _handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth(self):
                if self.headers.get("Authorization") != f"token {KEY}:{SECRET}":
                    self._send(401, {"exc_type": "AuthenticationError"})
                    return False
                if fake.fail_next:
                    status, body = fake.fail_next.pop(0)
                    self._send(status, body)
                    return False
                return True

            def do_GET(self):
                if not self._auth():
                    return
                u = urlparse(self.path)
                parts = [unquote(p) for p in u.path.split("/")[1:]]
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if parts == ["api", "method", "frappe.auth.get_logged_user"]:
                    return self._send(200, {"message": "labsync@example.org"})
                if parts[:3] == ["api", "resource", "Lab Test Template"]:
                    t = fake.templates.get(parts[3])
                    return self._send(200, {"data": t}) if t else self._send(404, {"exc_type": "DoesNotExistError"})
                if parts[:3] != ["api", "resource", "Lab Test"]:
                    return self._send(404, {"exc_type": "DoesNotExistError"})
                if len(parts) == 4:
                    d = fake.docs.get(parts[3])
                    return self._send(200, {"data": d}) if d else self._send(404, {"exc_type": "DoesNotExistError"})
                filters = json.loads(q.get("filters", "[]"))
                or_filters = json.loads(q.get("or_filters", "[]"))

                def ok(doc, f):
                    field, op, val = f
                    have = doc.get(field)
                    return {"=": have == val, "<": have < val}[op]

                out = [d for d in fake.docs.values() if all(ok(d, f) for f in filters)
                       and (not or_filters or any(ok(d, f) for f in or_filters))]
                out.sort(key=lambda d: d["creation"], reverse=True)
                return self._send(200, {"data": [{k: d[k] for k in ("name", "docstatus", "modified")} for d in out]})

            def do_PUT(self):
                if not self._auth():
                    return
                name = unquote(urlparse(self.path).path.split("/")[-1])
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.puts.append(copy.deepcopy(body))
                if fake.edit_before_put:
                    fake.edit_before_put(fake.docs[name])
                    fake.edit_before_put = None
                doc = fake.docs[name]
                if doc["docstatus"] == 1:
                    return self._send(417, {"exc_type": "UpdateAfterSubmitError"})
                if body.get("modified") != doc["modified"]:
                    return self._send(417, {"exc_type": "TimestampMismatchError", "_server_messages": json.dumps(
                        [json.dumps({"message": "Document has been modified after you have opened it"})])})
                doc.update({k: v for k, v in body.items() if k != "modified"})
                if body.get("docstatus") == 1:
                    for r in doc["normal_test_items"]:
                        if r["require_result_value"] and not r["allow_blank"] and not r["result_value"]:
                            return self._send(417, {"exc_type": "ValidationError"})
                doc["modified"] = datetime.now().isoformat(sep=" ")
                return self._send(200, {"data": doc})

        return H

    def close(self):
        self.server.shutdown()


@pytest.fixture
def erp():
    f = FakeFrappe()
    yield f
    f.close()


def _settings(erp, **kw):
    return {"enabled": True, "url": erp.url, "api_key": KEY, "api_secret": SECRET, "sample_field": "sample",
            "code_map": "", "overwrite": True, "submit": False, "match_patient": False, "wait_for_order_hours": 24,
            **kw}


def _sender(erp, **kw):
    plugin = plugins.get("erpnext_healthcare")
    return plugin.make_sender({"id": "d1", "name": "ERP", "type": "erpnext_healthcare", "timeout": 5},
                              _settings(erp, **kw))


def _report(sid="HLC-SC-2026-00001", *obs, patient="PAT-1"):
    return Report(specimen=Specimen(id=sid), patient=Patient(id=patient), observations=list(obs) or [
        Observation(code="HGB", value="13.2", name="Hemoglobin", flags=["N"], observed_at="2026-12-07T09:15:00"),
        Observation(code="WBC", value="12.5", name="White Blood Cell Count", flags=["H"]),
    ])


async def test_results_fill_the_draft_lab_test_found_by_sample_collection(erp):
    erp.add("HLC-LAB-2026-00001", [_row("", "Hemoglobin"), _row("", "White Blood Cell Count"), _row("", "Platelets")])
    s = _sender(erp)
    status, note = await s.send(_report(), {"received_at": datetime.now(UTC).isoformat()})
    await s.close()
    assert status == 200 and "saved HLC-LAB-2026-00001" in note and "(2 results)" in note
    rows = {r["lab_test_event"]: r for r in erp.docs["HLC-LAB-2026-00001"]["normal_test_items"]}
    assert rows["Hemoglobin"]["result_value"] == "13.2" and rows["White Blood Cell Count"]["result_value"] == "12.5"
    assert rows["White Blood Cell Count"]["lab_test_comment"] == "Flag: H" and rows["Hemoglobin"]["lab_test_comment"] == ""
    # Untouched fields of every row survive the child-table replace, and nothing gets submitted by default
    assert rows["Platelets"]["normal_range"] == "12-16" and rows["Platelets"]["result_value"] == ""
    assert erp.docs["HLC-LAB-2026-00001"]["docstatus"] == 0
    # Frappe date, local, no offset; the stamp read is sent back for its conflict check
    assert erp.puts[0]["result_date"] == "2026-12-07" and erp.puts[0]["modified"] == "2026-12-07 10:00:00.000001"


async def test_a_repeat_writes_nothing_and_still_counts_as_delivered(erp):
    erp.add("HLC-LAB-2026-00001", [_row("", "Hemoglobin"), _row("", "White Blood Cell Count")])
    s = _sender(erp)
    await s.send(_report(), {})
    status, note = await s.send(_report(), {})
    await s.close()
    assert len(erp.puts) == 1 and "already in HLC-LAB-2026-00001" in note


async def test_one_barcode_fills_every_lab_test_of_that_sample(erp):
    erp.add("LAB-A", [_row("", "Hemoglobin")])
    erp.add("LAB-B", [_row("Glucose", template="GLU")])
    erp.add("LAB-OTHER", [_row("", "White Blood Cell Count")], sample="HLC-SC-2026-00099")
    s = _sender(erp)
    report = _report("HLC-SC-2026-00001", Observation(code="HGB", name="Hemoglobin", value="13"),
                     Observation(code="GLU-01", value="5.4"))  # matched through the template's Lab Test Code
    _, note = await s.send(report, {})
    await s.close()
    assert erp.docs["LAB-A"]["normal_test_items"][0]["result_value"] == "13"
    assert erp.docs["LAB-B"]["normal_test_items"][0]["result_value"] == "5.4"
    assert erp.docs["LAB-OTHER"]["normal_test_items"][0]["result_value"] == ""


async def test_code_map_and_lab_test_name_as_barcode(erp):
    erp.add("HLC-LAB-2026-00007", [_row("", "Haemoglobin (Hb)")], sample="")
    s = _sender(erp, code_map="# Sysmex\nHGB = Haemoglobin (Hb)\n")
    _, note = await s.send(_report("HLC-LAB-2026-00007", Observation(code="HGB", value="11.1"),
                                   Observation(code="XYZ", value="1")), {})
    await s.close()
    assert erp.docs["HLC-LAB-2026-00007"]["normal_test_items"][0]["result_value"] == "11.1"
    assert "no row for XYZ" in note


async def test_submit_only_once_every_required_row_has_a_value(erp):
    erp.add("LAB-A", [_row("", "Hemoglobin"), _row("", "White Blood Cell Count")])
    erp.add("LAB-B", [_row("", "Hemoglobin", rid="b1"), _row("", "Platelets", rid="b2")])
    s = _sender(erp, submit=True)
    _, note = await s.send(_report(), {})
    await s.close()
    assert erp.docs["LAB-A"]["docstatus"] == 1 and erp.docs["LAB-B"]["docstatus"] == 0
    assert "submitted LAB-A" in note and "saved LAB-B" in note


async def test_a_technician_edit_in_between_is_not_overwritten(erp):
    erp.add("LAB-A", [_row("", "Hemoglobin"), _row("", "White Blood Cell Count")])

    def tech(doc):
        doc["normal_test_items"][1]["result_value"] = "9.9"
        doc["modified"] = "2026-12-07 10:05:00"

    erp.edit_before_put = tech
    s = _sender(erp, overwrite=False)
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {})
    assert e.value.retryable and not e.value.halt
    await s.send(_report(), {})  # next try reads it again
    await s.close()
    rows = erp.docs["LAB-A"]["normal_test_items"]
    assert rows[0]["result_value"] == "13.2" and rows[1]["result_value"] == "9.9"


async def test_already_submitted_with_the_same_values_is_delivered_otherwise_parked(erp):
    erp.add("LAB-A", [_row("", "Hemoglobin", "13.2"), _row("", "White Blood Cell Count", "12.5")], docstatus=1)
    s = _sender(erp)
    status, note = await s.send(_report(), {})
    assert "already in" in note and not erp.puts
    erp.docs["LAB-A"]["normal_test_items"][0]["result_value"] = "14"
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {})
    await s.close()
    assert not e.value.retryable and "already submitted" in str(e.value)


async def test_no_lab_test_yet_keeps_the_result_queued_until_the_wait_runs_out(erp):
    s = _sender(erp)
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {"received_at": datetime.now(UTC).isoformat()})
    assert e.value.retryable and not e.value.halt  # only this sample: the rest of the queue still goes
    old = (datetime.now(UTC) - timedelta(hours=30)).isoformat()
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {"received_at": old})
    await s.close()
    assert not e.value.retryable


async def test_unmatched_results_are_parked_with_the_row_names(erp):
    erp.add("LAB-A", [_row("", "Hemoglobin")])
    s = _sender(erp)
    with pytest.raises(DeliveryError) as e:
        await s.send(_report("HLC-SC-2026-00001", Observation(code="ZZZ", value="1")), {})
    await s.close()
    assert not e.value.retryable and "ZZZ" in str(e.value) and "Hemoglobin" in str(e.value)


async def test_patient_match_is_opt_in(erp):
    erp.add("LAB-A", [_row("", "Hemoglobin")], sample="", patient="PAT-9")
    s = _sender(erp)
    with pytest.raises(DeliveryError):
        await s.send(_report("", Observation(code="Hemoglobin", value="1"), patient="PAT-9"), {})
    await s.close()
    s = _sender(erp, match_patient=True)
    await s.send(_report("", Observation(code="Hemoglobin", value="1"), patient="PAT-9"), {})
    await s.close()
    assert erp.docs["LAB-A"]["normal_test_items"][0]["result_value"] == "1"


@pytest.mark.parametrize("status,body,retryable", [
    (401, {"exc_type": "AuthenticationError"}, True),
    (403, {"exc_type": "PermissionError"}, True),
    (404, {"exc_type": "DoesNotExistError"}, True),  # wrong address / app missing: keep queued
    (500, {"exc": "boom"}, True),
    (502, {}, True),
    (429, {}, True),
    (417, {"exc_type": "ValidationError", "_server_messages": json.dumps([json.dumps({"message": "<b>Bad</b> value"})])},
     False),
])
async def test_answers_that_keep_results_queued(erp, status, body, retryable):
    erp.add("LAB-A", [_row("", "Hemoglobin")])
    erp.fail_next = [(status, body)]
    s = _sender(erp)
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {})
    await s.close()
    assert e.value.retryable is retryable
    if status == 417:
        assert "Bad value" in str(e.value)


async def test_wrong_secret_and_unreachable_site_keep_results_queued(erp):
    s = _sender(erp, api_secret="wrong")
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {})
    await s.close()
    assert e.value.retryable and e.value.halt and e.value.status == 401
    s = _sender(erp, url=f"http://127.0.0.1:{free_port()}")
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {})
    await s.close()
    assert e.value.retryable and e.value.halt


async def test_not_set_up_and_connection_test(erp):
    s = _sender(erp, api_secret="")
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {})
    assert e.value.retryable
    await s.close()
    s = _sender(erp)
    assert "labsync@example.org" in await s.test()
    await s.close()


def test_plugin_is_off_by_default_and_offers_its_destination_when_on(erp):
    cfg = default_config()
    assert cfg["plugins"]["erpnext_healthcare"]["enabled"] is False
    assert "erpnext_healthcare" not in plugins.lab_destination_types(cfg)
    cfg["plugins"]["erpnext_healthcare"]["enabled"] = True
    assert plugins.lab_destination_types(cfg)["erpnext_healthcare"] == "ERPNext Healthcare"
    assert any("API key" in p for p in validate(cfg))
    cfg["plugins"]["erpnext_healthcare"].update(url=erp.url, api_key=KEY, api_secret=SECRET)
    dest = new_destination("erpnext_healthcare")
    cfg["destinations"] = [dest]
    assert not [p for p in validate(cfg) if "ERPNext" in p]
    sender = make_sender(dest, plugins.settings_for(cfg, "erpnext_healthcare"))
    assert sender.base == erp.url
    assert ("api_secret" in plugins.get("erpnext_healthcare").secret_fields)


def test_code_map_and_server_message_parsing():
    assert parse_code_map("WBC = White Blood Cell Count\n# c\n\nhb a1c=HbA1c") == {
        "wbc": "White Blood Cell Count", "hba1c": "HbA1c"}
    with pytest.raises(ValueError):
        parse_code_map("WBC White")
    assert server_message("<html>Not Found</html>") == "Not Found"


async def test_a_sample_waiting_for_its_lab_test_does_not_hold_up_the_queue(erp, tmp_path):
    erp.add("LAB-A", [_row("", "Hemoglobin")], sample="S2")
    db = Database(tmp_path / "x.db")
    db.store_message(LabMessage(device_id="dev1", protocol="astm", reports=[
        _report("S1", Observation(code="HGB", name="Hemoglobin", value="1")),
        _report("S2", Observation(code="HGB", name="Hemoglobin", value="2"))]), lambda r: ["d1"])
    dest = {**new_destination("http"), "id": "d1", "type": "erpnext_healthcare",
            "_plugin_settings": _settings(erp)}
    w = DestinationWorker(dest, db, lambda d: {}, lambda d: None)
    assert await w.drain() == 1  # S1 has no Lab Test yet and is retried later; S2 still went
    assert erp.docs["LAB-A"]["normal_test_items"][0]["result_value"] == "2"
    assert db.outbox_stats()["d1"] == {"pending": 1, "sent": 1}
    await w.sender.close()
