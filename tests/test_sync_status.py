"""Sync status of results and imaging studies, the imaging details decoded from headers, and
'Clear synced' (which must never touch anything that hasn't gone through)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from dicom_helpers import make_dataset
from labsync import sync_status
from labsync.engine import Engine
from labsync.imaging.receiver import dicom_meta, person_name
from labsync.imaging.store import Store
from labsync.models import LabMessage, Observation, Report
from labsync.storage.db import SIMULATION, Database

# --------------------------------------------------------------------------- the status words


def test_lab_state_says_what_happened_in_words_and_colours_only_failures_red():
    synced = sync_status.lab_state(["sent", "sent"])
    assert synced.state == sync_status.SYNCED and synced.label == "✓ Synced" and synced.tag == "synced"
    failed = sync_status.lab_state(["sent", "failed"], has_error=True)
    assert failed.label == "✕ Failed (1 of 2)" and failed.tag == "failed"
    assert sync_status.lab_state(["pending"], has_error=True).label == "⚠ Retrying"
    assert sync_status.lab_state(["pending"], has_error=True).tag == "attention"
    assert sync_status.lab_state(["pending", "sending"]).label == "… Sending"
    assert sync_status.lab_state(["pending"]).tag == "sending"
    assert sync_status.lab_state([]).state == sync_status.NOT_ROUTED
    assert sync_status.lab_state(["pending"], corrected=True).label == "… Resending correction"
    assert sync_status.lab_state(["sent"], corrected=True).label == "✓ Synced (correction)"
    # Only failures are red; everything else has its own colour
    reds = {s for s in (sync_status.SYNCED, sync_status.SENDING, sync_status.RETRYING, sync_status.HELD,
                        sync_status.FAILED, sync_status.NOT_ROUTED) if sync_status.TAGS[s] == "failed"}
    assert reds == {sync_status.FAILED}


def test_imaging_state():
    assert sync_status.imaging_state({"done": 12}).state == sync_status.SYNCED
    assert sync_status.imaging_state({"done": 3, "failed": 1}).label == "✕ Failed (1 image)"
    assert sync_status.imaging_state({"held": 2, "done": 1}).state == sync_status.HELD
    assert sync_status.imaging_state({"pending": 2, "done": 1}).label == "… Sending (1 of 3)"
    assert sync_status.imaging_state({"pending": 2}, has_error=True).state == sync_status.RETRYING
    assert sync_status.imaging_state({}).state == sync_status.NOT_ROUTED


# --------------------------------------------------------------------------- imaging details


def test_dicom_header_is_decoded_like_a_lab_patient():
    ds = make_dataset(accession="ACC-77", patient_id="MR123", modality="CT")
    ds.PatientName = "Mensah^Ama^Serwaa"
    ds.PatientBirthDate = "19850412"
    ds.PatientSex = "F"
    ds.StudyDate = "20261212"
    ds.StudyTime = "093015"
    ds.ReferringPhysicianName = "Owusu^Kofi^^Dr"
    ds.BodyPartExamined = "CHEST"
    ds.InstitutionName = "Nyaho"
    meta = dicom_meta(ds)
    assert meta["patient_name"] == "Ama Serwaa Mensah"  # given middle family, as for analyzer results
    assert meta["accession_number"] == "ACC-77" and meta["patient_id"] == "MR123" and meta["modality"] == "CT"
    assert meta["study_date"] == "2026-12-12 09:30"
    assert meta["patient_birth_date"] == "1985-04-12"
    assert meta["referring_physician"] == "Dr Kofi Owusu"
    assert meta["body_part"] == "CHEST" and meta["patient_sex"] == "F" and meta["institution"] == "Nyaho"
    assert person_name("Doe^John=山田^太郎") == "John Doe"
    assert person_name("") == ""


def _instance(store: Store, tmp: Path, study: str, n: int, dests: list[str], **extra) -> int:
    path = tmp / f"{study}-{n}.dcm"
    path.write_bytes(b"DICM")
    iid, _ = store.add_instance({
        "sop_instance_uid": f"{study}.{n}", "sop_class_uid": "1.2", "study_instance_uid": study,
        "series_instance_uid": "s", "accession_number": f"A-{study}", "patient_id": "P1",
        "patient_name": "Ama Mensah", "study_description": "Chest", "modality": "CR", "calling_ae": "XRAY1",
        "peer_ip": "10.0.0.5", "path": str(path), "size": 4, **extra}, dests)
    return iid


def test_studies_carry_decoded_details_and_unrouted_studies_are_listed(tmp_path):
    store = Store(tmp_path / "imaging.db")
    _instance(store, tmp_path, "1.1", 1, ["pacs"], study_date="2026-12-12 09:30", patient_sex="F")
    _instance(store, tmp_path, "1.2", 1, [])  # arrived before any destination was set up
    studies = {s["study_instance_uid"]: s for s in store.recent_studies()}
    assert studies["1.1"]["study_date"] == "2026-12-12 09:30" and studies["1.1"]["patient_sex"] == "F"
    assert studies["1.2"]["destinations"] == {}
    assert [s["study_instance_uid"] for s in store.recent_studies(search="A-1.2")] == ["1.2"]
    assert store.recent_studies(since=time.time() + 60) == []


def test_old_imaging_queue_gets_the_new_columns(tmp_path):
    import sqlite3

    db = sqlite3.connect(tmp_path / "imaging.db")
    db.executescript("CREATE TABLE instances (id INTEGER PRIMARY KEY AUTOINCREMENT, sop_instance_uid TEXT NOT NULL,"
                     " sop_class_uid TEXT, study_instance_uid TEXT, series_instance_uid TEXT, accession_number TEXT,"
                     " patient_id TEXT, patient_name TEXT, study_description TEXT, modality TEXT, calling_ae TEXT,"
                     " peer_ip TEXT, path TEXT NOT NULL, size INTEGER NOT NULL, received_at REAL NOT NULL,"
                     " superseded INTEGER NOT NULL DEFAULT 0, file_deleted INTEGER NOT NULL DEFAULT 0)")
    db.close()
    store = Store(tmp_path / "imaging.db")
    Store(tmp_path / "imaging.db")  # opening twice is fine
    _instance(store, tmp_path, "9", 1, ["pacs"], body_part="HAND")
    assert store.recent_studies()[0]["body_part"] == "HAND"


# --------------------------------------------------------------------------- clear synced: imaging


def _deliver(store: Store, iid: int, dest: str, state: str) -> None:
    store.mark(iid, dest, state, error="boom" if state != "done" else None)


def test_clear_synced_imaging_keeps_any_study_not_fully_delivered(tmp_path):
    store = Store(tmp_path / "imaging.db")
    done = [_instance(store, tmp_path, "done", n, ["pacs", "cloud"]) for n in range(3)]
    for iid in done:
        _deliver(store, iid, "pacs", "done")
        _deliver(store, iid, "cloud", "done")
    mixed = [_instance(store, tmp_path, "mixed", n, ["pacs"]) for n in range(2)]
    _deliver(store, mixed[0], "pacs", "done")
    _deliver(store, mixed[1], "pacs", "failed")
    held = _instance(store, tmp_path, "held", 1, ["pacs"])
    _deliver(store, held, "pacs", "held")
    _instance(store, tmp_path, "pending", 1, ["pacs"])
    _instance(store, tmp_path, "unrouted", 1, [])

    assert store.synced_counts() == (1, 3)
    studies, images, paths = store.clear_synced()
    assert (studies, images) == (1, 3) and len(paths) == 3
    left = {s["study_instance_uid"] for s in store.recent_studies()}
    assert left == {"mixed", "held", "pending", "unrouted"}  # a study is never split
    assert store.synced_counts() == (0, 0)
    assert store.clear_synced() == (0, 0, [])


# --------------------------------------------------------------------------- clear synced: lab results


def _msg(specimen: str) -> LabMessage:
    r = Report()
    r.specimen.id = specimen
    r.observations = [Observation(code="GLU", value="5.5")]
    return LabMessage(device_id="dev1", protocol="astm", raw=specimen.encode(), reports=[r])


def _stored(db: Database, specimen: str, dests: list[str]) -> int:
    _, stored = db.store_message(_msg(specimen), lambda rep: dests)
    return stored[0][0]


def _outbox(db: Database, report_id: int) -> dict[str, int]:
    return {r["destination_id"]: r["id"] for r in db.query("SELECT id, destination_id FROM outbox WHERE report_id=?",
                                                         (report_id,))}


def test_clear_synced_results_deletes_only_what_went_everywhere(tmp_path):
    db = Database(tmp_path / "x.db")
    ok = _stored(db, "OK", ["a", "b"])
    for oid in _outbox(db, ok).values():
        db.mark_sent(oid, 200)
    half = _stored(db, "HALF", ["a", "b"])
    db.mark_sent(_outbox(db, half)["a"], 200)
    failed = _stored(db, "FAILED", ["a"])
    db.mark_failed(_outbox(db, failed)["a"], "HTTP 400", 400)
    retrying = _stored(db, "RETRY", ["a"])
    db.mark_retry(_outbox(db, retrying)["a"], "refused", 30)
    _stored(db, "QC", [])  # never routed
    corrected = _stored(db, "CORR", ["a"])
    db.mark_sent(_outbox(db, corrected)["a"], 200)
    db.correct_report(corrected, specimen_id="CORR2", reason="wrong tube", corrected_by="lab")  # resend pending

    assert db.synced_count() == 1
    assert db.clear_synced() == 1
    left = {r["specimen_id"] for r in db.recent_reports()}
    assert left == {"HALF", "FAILED", "RETRY", "QC", "CORR2"}
    assert db.query("SELECT COUNT(*) AS n FROM outbox WHERE report_id=?", (ok,))[0]["n"] == 0
    assert db.query("SELECT COUNT(*) AS n FROM observations WHERE report_id=?", (ok,))[0]["n"] == 0
    raws = {bytes(r["raw"]) for r in db.query("SELECT raw FROM messages")}
    assert b"OK" not in raws and b"FAILED" in raws  # its raw message went with it, the others stay

    db.mark_sent(_outbox(db, corrected)["a"], 200)  # the correction went through: now it is synced
    assert db.synced_count() == 1
    db.close()


def test_a_message_shared_with_an_unsynced_result_is_kept(tmp_path):
    db = Database(tmp_path / "x.db")
    a, b = Report(), Report()
    a.specimen.id, b.specimen.id = "A", "B"
    _, stored = db.store_message(LabMessage(device_id="d", protocol="astm", raw=b"AB", reports=[a, b]),
                                 lambda rep: ["x"])
    db.mark_sent(_outbox(db, stored[0][0])["x"], 200)
    assert db.clear_synced() == 1
    assert db.query("SELECT COUNT(*) AS n FROM messages")[0]["n"] == 1
    db.close()


# --------------------------------------------------------------------------- engine, simulation data space


@pytest.mark.parametrize("space", ["live", SIMULATION])
def test_engine_clears_results_and_image_files_in_its_own_data_space(tmp_path, space):
    db = Database(tmp_path / "labsync.db", data_space=space)
    rid = _stored(db, "S1", ["a"])
    db.mark_sent(_outbox(db, rid)["a"], 200)
    keep = _stored(db, "S2", ["a"])
    (tmp_path / "imaging").mkdir()
    store = Store(tmp_path / "imaging" / "imaging.db")
    images = tmp_path / "imaging" / "images" / "20261212" / "study"
    images.mkdir(parents=True)
    iid = _instance(store, images, "st", 1, ["pacs"])
    _deliver(store, iid, "pacs", "done")
    engine = Engine({"devices": [], "destinations": []}, db)
    assert engine.simulation == (space == SIMULATION)
    assert engine.synced_counts() == {"results": 1, "studies": 1, "images": 1}
    out = asyncio.run(engine.clear_synced())
    assert out == {"results": 1, "studies": 1, "images": 1}
    assert not list(images.parent.parent.rglob("*.dcm"))
    assert not images.exists()  # empty folders tidied
    assert [r["id"] for r in db.recent_reports()] == [keep]
    db.close()
