"""Correcting a stored result (wrong patient, specimen or value entered on the instrument)."""

from __future__ import annotations

import gc
import json
import socket
import sqlite3

import pytest
from aiohttp import web

from labsync.config import new_destination
from labsync.models import LabMessage, Observation, Report
from labsync.outbound import formats
from labsync.outbound.dispatcher import DestinationWorker
from labsync.protocols.hl7.message import report_to_oru
from labsync.storage.db import SIMULATION, CorrectionError, Database


def _report(specimen: str = "WRONG-1") -> Report:
    r = Report()
    r.specimen.id = specimen
    r.patient.id = "P-OLD"
    r.patient.name.family = "Mensah"
    r.patient.name.given = "Ama"
    r.observations = [Observation(code="GLU", value="55", units="mmol/L", flags=["H"], status="F"),
                      Observation(code="HGB", value="12.1", units="g/dL")]
    return r


def _store(db: Database, dests=("d1",)) -> int:
    _, stored = db.store_message(LabMessage(device_id="dev1", protocol="astm", raw=b"raw-as-sent",
                                            reports=[_report()]), lambda r: list(dests))
    return stored[0][0]


def _fix(db: Database, rid: int, **kw):
    return db.correct_report(rid, reason=kw.pop("reason", "wrong barcode scanned"),
                             corrected_by=kw.pop("corrected_by", "lab tech"), **kw)


def test_correction_rewrites_the_result_and_keeps_an_audit_trail(tmp_path):
    db = Database(tmp_path / "x.db")
    rid = _store(db)
    out = _fix(db, rid, specimen_id="RIGHT-9", patient={"id": "P-NEW", "family": "Owusu", "given": "Kofi", "sex": "m"},
               observations={0: {"value": "5.5", "flags": ""}})
    assert out["revision"] == 1
    assert {c["field"] for c in out["changes"]} == {"Specimen ID", "Patient ID", "Family name", "Given name", "Sex",
                                                    "GLU value", "GLU flags"}
    rep = db.load_report(rid)
    assert (rep.specimen.id, rep.patient.id, rep.patient.name.full, rep.patient.sex) == ("RIGHT-9", "P-NEW",
                                                                                        "Kofi Owusu", "M")
    glu, hgb = rep.observations
    assert (glu.value, glu.flags, glu.status) == ("5.5", [], "C")  # marked corrected
    assert (hgb.value, hgb.status) == ("12.1", "")  # untouched
    row = db.query("SELECT specimen_id, patient_id, patient_name, abnormal_count, revision, corrected_at"
                   " FROM reports WHERE id=?", (rid,))[0]
    assert (row["specimen_id"], row["patient_id"], row["abnormal_count"], row["revision"]) == ("RIGHT-9", "P-NEW", 0, 1)
    assert [r["value"] for r in db.query("SELECT value FROM observations WHERE report_id=? ORDER BY id", (rid,))] == \
        ["5.5", "12.1"]
    # The instrument's message is never changed
    assert db.report_message_raw(rid)[0] == b"raw-as-sent"
    # Audit: who, when, why, what, and the whole result as it was
    (hist,) = db.report_corrections(rid)
    assert (hist["revision"], hist["corrected_by"], hist["reason"]) == (1, "lab tech", "wrong barcode scanned")
    assert json.loads(hist["previous_json"])["specimen"]["id"] == "WRONG-1"
    assert {"field": "Specimen ID", "old": "WRONG-1", "new": "RIGHT-9"} in json.loads(hist["changes"])
    # Found by the old and the new specimen ID
    assert [r["id"] for r in db.recent_reports(search="WRONG-1")] == [rid]
    assert [r["id"] for r in db.recent_reports(search="RIGHT-9")] == [rid]
    assert db.recent_reports()[0]["revision"] == 1
    # A second correction stacks
    _fix(db, rid, observations={1: {"value": "11.9"}}, reason="value keyed wrong")
    assert [h["revision"] for h in db.report_corrections(rid)] == [1, 2]
    assert db.load_report(rid).correction["previous"]["delivery_key"].endswith("-r1")
    db.close()


@pytest.mark.parametrize("kw, message", [
    ({}, "nothing was changed"),
    ({"specimen_id": "WRONG-1"}, "nothing was changed"),
    ({"specimen_id": "X", "reason": " "}, "reason"),
    ({"specimen_id": "X", "corrected_by": ""}, "who"),
    ({"specimen_id": ""}, "cannot be emptied"),
    ({"patient": {"birth_date": "12/03/1980"}}, "YYYY-MM-DD"),
    ({"patient": {"sex": "Z"}}, "sex"),
    ({"observations": {5: {"value": "1"}}}, "no result #6"),
    ({"observations": {0: {"value": ""}}}, "cannot be emptied"),
])
def test_bad_corrections_are_refused_and_change_nothing(tmp_path, kw, message):
    db = Database(tmp_path / "x.db")
    rid = _store(db)
    with pytest.raises(CorrectionError, match=message):
        _fix(db, rid, **kw)
    assert db.report_corrections(rid) == []
    assert db.load_report(rid).specimen.id == "WRONG-1"
    db.close()


def test_correction_requeues_every_delivery(tmp_path):
    db = Database(tmp_path / "x.db")
    rid = _store(db, ("sent-dest", "failed-dest", "waiting-dest"))
    ob = {r["destination_id"]: r["id"] for r in db.query("SELECT id, destination_id FROM outbox")}
    db.mark_sent(ob["sent-dest"], 200)
    db.mark_failed(ob["failed-dest"], "no Lab Test for WRONG-1", 404)
    out = _fix(db, rid, specimen_id="RIGHT-9")
    assert out["resent_to"] == ["sent-dest"]
    assert out["queued"] == ["failed-dest", "sent-dest", "waiting-dest"]
    rows = {r["destination_id"]: r for r in db.query("SELECT * FROM outbox")}
    assert {d: (r["status"], r["attempts"], r["last_error"]) for d, r in rows.items()} == {
        d: ("pending", 0, None) for d in rows}
    assert rows["sent-dest"]["sent_revision"] == 0  # what that destination has now
    assert db.report_corrections(rid)[0]["resent_to"] == "sent-dest"
    db.close()


def test_a_send_of_the_old_revision_does_not_swallow_the_correction(tmp_path):
    db = Database(tmp_path / "x.db")
    rid = _store(db, ("d1", "d2"))
    due = {r["outbox_id"]: r for r in db.due_outbox("d1") + db.due_outbox("d2")}
    assert {r["revision"] for r in due.values()} == {0}
    _fix(db, rid, specimen_id="RIGHT-9")  # saved while revision 0 was on the wire
    ids = sorted(due)
    db.mark_sent(ids[0], 200, revision=0)
    db.mark_failed(ids[1], "HTTP 422", 422, revision=0)
    assert {r["status"] for r in db.query("SELECT status FROM outbox")} == {"pending"}
    db.mark_sent(ids[0], 200, revision=1)
    assert db.query("SELECT status, sent_revision FROM outbox WHERE id=?", (ids[0],))[0][:] == ("sent", 1)
    db.close()


def test_older_database_gets_the_new_columns(tmp_path):
    path = tmp_path / "old.db"
    db = Database(path)
    rid = _store(db)
    db.close()
    # Make it look like a database written before corrections existed
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE report_corrections")
    conn.execute("ALTER TABLE reports DROP COLUMN revision")
    conn.execute("ALTER TABLE reports DROP COLUMN corrected_at")
    conn.execute("ALTER TABLE outbox DROP COLUMN sent_revision")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    db = Database(path)
    assert db.recent_reports()[0]["revision"] == 0
    assert _fix(db, rid, specimen_id="RIGHT-9")["revision"] == 1
    db.close()
    Database(path).close()  # and opening it again is a no-op


def test_simulation_database_corrects_only_its_own_results(tmp_path):
    db = Database(tmp_path / "sim.db", data_space=SIMULATION)
    rid = _store(db)
    assert _fix(db, rid, specimen_id="SIM-RIGHT")["revision"] == 1
    db.close()


def test_payload_formats_mark_the_correction(tmp_path):
    db = Database(tmp_path / "x.db")
    rid = _store(db)
    original = db.load_report(rid)
    assert original.delivery_key == original.id
    assert formats.correction_block(original) is None
    assert "correction" not in formats.legacy_json(original, {"received_at": "2026-12-01T08:00:00+00:00"})
    _fix(db, rid, specimen_id="RIGHT-9", observations={0: {"value": "5.5"}})
    rep = db.load_report(rid)
    assert rep.delivery_key == f"{original.id}-r1"
    ctx = {"received_at": "2026-12-01T08:00:00+00:00", "simulated": True}

    legacy = formats.legacy_json(rep, ctx)
    assert legacy["patient"]["sample_id"] == "RIGHT-9"
    for block in (legacy["correction"], legacy["patient"]["correction"]):
        assert block["revision"] == 1
        assert block["supersedes"] == original.id
        assert block["previous_sample_id"] == "WRONG-1"
        assert block["reason"] == "wrong barcode scanned"
        assert "+" not in block["corrected_at"] and "Z" not in block["corrected_at"]  # naive, like the rest
    # The correction is newer than anything sent for the sample before it, so its values win
    assert legacy["timestamp"] > formats.local_naive_ts(ctx["received_at"])
    assert "+" not in legacy["timestamp"]
    assert legacy["patient"]["simulated"] is True  # simulation markers are kept

    native = formats.labsync_json(rep, ctx)
    assert native["revision"] == 1 and native["correction"]["previous_patient_id"] == "P-OLD"
    assert native["results"][0]["status"] == "C"

    bundle = formats.fhir_bundle(rep, ctx)
    dr = bundle["entry"][-1]
    assert dr["resource"]["status"] == "corrected"
    assert dr["request"]["ifNoneExist"].endswith(f"|{original.id}-r1")
    obs = [e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Observation"]
    assert obs[0]["status"] == "corrected"

    oru = report_to_oru(rep).split("\r")
    obr = next(s for s in oru if s.startswith("OBR")).split("|")
    assert obr[25] == "C"
    obx = next(s for s in oru if s.startswith("OBX")).split("|")
    assert obx[11] == "C"
    db.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def gateway():
    """Stands in for core-api-v2's device gateway: drops a repeat of an Idempotency-Key it has stored."""
    stored: dict[str, dict] = {}
    calls: list[dict] = []

    async def results(request: web.Request):
        key = request.headers.get("Idempotency-Key", "")
        body = await request.json()
        calls.append({"key": key, "headers": dict(request.headers), "body": body})
        stored.setdefault(key, body)
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_post("/results", results)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    yield f"http://127.0.0.1:{port}/results", stored, calls
    await runner.cleanup()


async def test_delivered_result_is_sent_again_as_a_correction(tmp_path, gateway):
    url, stored, calls = gateway
    db = Database(tmp_path / "x.db")
    rid = _store(db)
    dest = {**new_destination("http"), "id": "d1", "url": url, "payload_format": "legacy"}
    w = DestinationWorker(dest, db, lambda d: {}, lambda d: None)
    assert await w.drain() == 1
    first_key = calls[0]["key"]
    _fix(db, rid, specimen_id="RIGHT-9", patient={"id": "P-NEW"})
    assert await w.drain() == 1
    assert len(calls) == 2
    second = calls[1]
    assert second["key"] == f"{first_key}-r1"  # a new key, so the receiver stores it instead of dropping it
    assert second["headers"]["X-LabSync-Revision"] == "1"
    assert second["headers"]["X-LabSync-Report-Id"] == first_key
    assert second["body"]["patient"]["sample_id"] == "RIGHT-9"
    assert second["body"]["patient"]["correction"]["supersedes"] == first_key
    assert len(stored) == 2
    assert db.query("SELECT status, sent_revision FROM outbox")[0][:] == ("sent", 1)
    await w.stop()
    db.close()


def test_correct_dialog_collects_only_what_changed(tmp_path):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    try:
        from labsync.gui import theme
        from labsync.gui.correction import CorrectReportDialog

        theme.apply(root, "light", "normal")
        root.geometry("1200x800")
        saved = []

        def save(changes):
            if changes["reason"] == "fail":
                raise CorrectionError("nothing was changed")
            saved.append(changes)
            return {"revision": 1}

        rep = _report()
        dlg = CorrectReportDialog(root, rep, {"device": "Mindray BS-240", "received_at": "2026-12-10T08:00:00+00:00"},
                                  ["Serenity"], save, corrected_by="ama")
        root.update()
        assert dlg.winfo_reqheight() <= 900  # fits a 1080p screen at 100 %
        with pytest.raises(ValueError, match="Nothing was changed"):
            dlg.collect()
        dlg.v_specimen.set("RIGHT-9")
        dlg.v_family.set("Owusu")
        dlg.tree.selection_set("0")
        root.update()
        assert dlg.v_value.get() == "55"
        dlg.v_value.set("5.5")
        dlg.v_flags.set("")
        assert dlg.tree.item("0", "tags") == ("edited",)
        with pytest.raises(ValueError, match="reason"):
            dlg.collect()
        dlg.v_reason.set("wrong barcode")
        changes = dlg.collect()
        assert changes == {"reason": "wrong barcode", "corrected_by": "ama", "specimen_id": "RIGHT-9",
                           "patient": {"family": "Owusu"}, "observations": {0: {"value": "5.5", "flags": ""}}}
        dlg._ok()
        assert saved == [changes] and dlg.result == changes
        del dlg
    finally:
        root.destroy()
        del root
        # Collect the dialog's Tk variables here, on the main thread. Left to a later collection they can be
        # finalised on another test's worker thread, which Tcl answers with a fatal error on Windows.
        gc.collect()
