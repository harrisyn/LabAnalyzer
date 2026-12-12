"""The window's hot paths: the imaging study list, the counters, reads that must not wait for the
engine's writes, the in-place list refresh and the device grid."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest
from pydicom.uid import generate_uid

from dicom_helpers import make_dataset, send, wait_until
from labsync.imaging.store import Store
from labsync.models import LabMessage, Observation, Report, Specimen
from labsync.storage.db import Database
from test_imaging import (  # noqa: F401  (fixture)
    port_of,
    serenity,  # noqa: F401  (fixture)
    svc,
)

OLD_RECENT_STUDIES = """
SELECT i.study_instance_uid, MAX(i.patient_name) AS patient_name, MAX(i.patient_id) AS patient_id,
       MAX(i.accession_number) AS accession_number, MAX(i.modality) AS modality,
       MAX(i.study_description) AS study_description, MAX(i.calling_ae) AS calling_ae,
       MIN(i.received_at) AS first_received, MAX(i.received_at) AS last_received,
       COUNT(DISTINCT i.id) AS instances
FROM instances i
WHERE i.superseded = 0
GROUP BY i.study_instance_uid
ORDER BY last_received DESC LIMIT ?"""


def _fill(store: Store, studies: int, per_study: int, with_null: bool = True) -> None:
    rows, deliveries = [], []
    iid = 0
    base = time.time() - 10_000
    for s in range(studies):
        uid = None if (with_null and s == studies // 2) else f"1.2.{s}"
        for k in range(per_study):
            iid += 1
            rows.append((iid, f"sop.{s}.{k}", "1.2", uid, "series", f"A{s}", f"P{s}", f"Name {s}", "CT HEAD", "CT",
                         "CT1", "10.0.0.9", f"/x/{iid}.dcm", 1000, base + s * 10 + k, 1 if k == 0 and s % 3 == 0 else 0,
                         0))
            for dest in ("pacs", "cloud"):
                state = ("done", "held", "failed", "pending")[(s + k + len(dest)) % 4]
                deliveries.append((iid, dest, state, 1, 0, None, "err" if state != "done" else None, None,
                                   base, None))
        if s % 4 == 0:  # an instance without deliveries (no destination at the time)
            iid += 1
            rows.append((iid, f"lone.{s}", "1.2", uid, "series", "", "", "", "", "CT", "CT1", "", f"/x/{iid}.dcm", 1,
                         base + s * 10 + 9, 0, 0))
    with store.transaction() as db:
        db.executemany("INSERT INTO instances (id, sop_instance_uid, sop_class_uid, study_instance_uid,"
                       " series_instance_uid, accession_number, patient_id, patient_name, study_description, modality,"
                       " calling_ae, peer_ip, path, size, received_at, superseded, file_deleted)"
                       " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        db.executemany("INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?,?)", deliveries)


def test_recent_studies_matches_the_full_aggregate(tmp_path):
    store = Store(tmp_path / "imaging.db")
    _fill(store, studies=40, per_study=7)
    with store.connect() as db:
        for limit in (1, 5, 17, 40, 100):
            expected = [dict(r) for r in db.execute(OLD_RECENT_STUDIES, (limit,))]
            got = store.recent_studies(limit=limit)
            # Every study received is listed, also one whose images were never queued for a destination
            assert [{k: g[k] for k in expected[0]} for g in got] == expected
            for g in got:
                states = db.execute(
                    "SELECT d.destination, d.state, COUNT(*) FROM deliveries d JOIN instances i ON i.id = d.instance_id"
                    " WHERE i.study_instance_uid IS ? AND i.superseded = 0 GROUP BY d.destination, d.state",
                    (g["study_instance_uid"],)).fetchall()
                assert {(d, s): n for d, s, n in states} == {
                    (d, s): n for d, e in g["destinations"].items() for s, n in e["counts"].items()}


def test_status_counters_use_the_partial_indexes(tmp_path):
    store = Store(tmp_path / "imaging.db")
    _fill(store, studies=5, per_study=3)
    with store.connect() as db:
        plan = " ".join(r[3] for r in db.execute(
            "EXPLAIN QUERY PLAN SELECT destination, state, COUNT(*) FROM deliveries WHERE state != 'done'"
            " GROUP BY destination, state"))
        assert "ix_deliveries_open" in plan
        plan = " ".join(r[3] for r in db.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*), COALESCE(SUM(size), 0) FROM instances WHERE file_deleted = 0"))
        assert "ix_instances_on_disk" in plan
    counts = store.counts()
    assert counts["files_on_disk"] > 0 and counts["totals"]["held"] > 0


def _message(device: str, n: int) -> LabMessage:
    report = Report(specimen=Specimen(id=f"S{n}"), observations=[Observation(code="GLU", value="5.0")])
    return LabMessage(device_id=device, protocol="astm", message_type="ORU", raw=b"x" * 10, reports=[report])


def test_reads_do_not_wait_for_a_long_write(tmp_path):
    db = Database(tmp_path / "labsync.db")
    db.store_message(_message("dev-1", 1))
    started, release = threading.Event(), threading.Event()

    def long_write() -> None:
        with db._tx() as c:
            c.execute("INSERT INTO messages (device_id, protocol, message_type, received_at) VALUES ('d','astm','x','t')")
            started.set()
            release.wait(5)

    t = threading.Thread(target=long_write)
    t.start()
    assert started.wait(5)
    t0 = time.monotonic()
    rows = db.recent_reports(limit=10)  # the window's thread
    waited = time.monotonic() - t0
    release.set()
    t.join()
    assert len(rows) == 1
    assert waited < 1.0
    # and committed writes are visible to the reader straight away
    db.store_message(_message("dev-1", 2))
    assert len(db.recent_reports(limit=10)) == 2
    db.close()


def test_in_memory_database_still_works():
    db = Database(":memory:")
    db.store_message(_message("dev-1", 1))
    assert db.counts_today()["reports"] == 1
    assert db.recent_messages()[0]["size"] == 10
    db.close()


def test_new_indexes_exist_on_an_old_database(tmp_path):
    path = tmp_path / "labsync.db"
    Database(path).close()
    c = sqlite3.connect(path)
    c.execute("DROP INDEX ix_outbox_status")
    c.execute("DROP INDEX ix_reports_device")
    c.commit()
    c.close()
    Database(path).close()  # opening again adds them
    c = sqlite3.connect(path)
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    c.close()
    assert {"ix_outbox_status", "ix_reports_device"} <= names


def test_receiver_lists_who_is_connected(svc):  # noqa: F811
    assert svc.status()["connected"] == []
    study = generate_uid()
    assert send(port_of(svc), [make_dataset(study_uid=study)]) == [0]
    status = svc.status()
    assert [s["ae_title"] for s in status["seen"]] == ["US_ROOM1"]
    assert status["seen"][0]["ip"] == "127.0.0.1"
    # the association was released after sending
    assert wait_until(lambda: svc.status()["connected"] == [])


# --------------------------------------------------------------------------- GUI (needs a display)


@pytest.fixture
def tk_root():
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    yield root
    root.destroy()


def test_replace_rows_updates_in_place(tk_root):
    from tkinter import ttk

    from labsync.gui.common import replace_rows, sort_tree

    frame = ttk.Frame(tk_root)
    tree = ttk.Treeview(frame, columns=("a", "b"), show="headings")
    rows = [(str(i), (f"r{i}", i), ()) for i in range(10, 0, -1)]
    replace_rows(tree, rows)
    assert list(tree.get_children()) == [str(i) for i in range(10, 0, -1)]
    tree.selection_set("5")
    calls: list[str] = []
    real_delete = tree.delete
    tree.delete = lambda *a: (calls.append("delete"), real_delete(*a))  # type: ignore[method-assign]

    # two new rows on top, one gone, one changed
    rows = [("12", ("r12", 12), ()), ("11", ("r11", 11), ("new",))] + [
        (str(i), (f"r{i}", i), ("abnormal",) if i == 7 else ()) for i in range(10, 1, -1)]
    replace_rows(tree, rows)
    assert list(tree.get_children()) == ["12", "11"] + [str(i) for i in range(10, 1, -1)]
    assert tuple(tree.item("7", "tags")) == ("abnormal",)
    assert tree.selection() == ("5",)
    assert calls == ["delete"]  # just the one row that went away, no rebuild

    # a sort by column survives the next refresh
    sort_tree(tree, "b", False)
    assert list(tree.get_children())[:2] == ["2", "3"]
    replace_rows(tree, rows + [("1", ("r1", 1), ())])
    assert list(tree.get_children())[:3] == ["1", "2", "3"]


def test_device_grid_updates_cards_in_place(tk_root):
    from labsync.gui import theme
    from labsync.gui.device_grid import DeviceGrid, Tile

    theme.apply(tk_root, "light")
    seen: list[tuple[str, str]] = []
    grid = DeviceGrid(tk_root, on_select=lambda k: seen.append(("select", k)), on_edit=lambda k: seen.append(("edit", k)),
                      on_toggle=lambda k: seen.append(("toggle", k)), on_reconnect=lambda k: None,
                      on_results=lambda k: None, on_imaging_settings=lambda: None, on_open_imaging=lambda: None)
    grid.pack(fill="both", expand=True)

    def tile(key: str, peers: list[str]) -> Tile:
        return Tile(key=key, kind="device", title=key, subtitle="Generic ASTM", state="Connected", tone="ok",
                    endpoint="Listening on port 5000", peers=peers)

    grid.show([tile("a", []), tile("b", ["10.0.0.5:4000"])])
    card_a = grid.cards["a"]
    assert card_a.peer_labels[0].cget("text") == "None connected"
    grid.show([tile("a", ["10.0.0.7:5100", "10.0.0.8:5200"]), tile("b", [])])
    assert grid.cards["a"] is card_a  # same widgets, new text
    assert [lbl.cget("text").strip() for lbl in card_a.peer_labels] == ["10.0.0.7:5100", "10.0.0.8:5200"]
    assert card_a.l_peers_title.cget("text") == "Connected devices · 2"
    grid.show([tile("b", [])])
    assert "a" not in grid.cards
    card_b = grid.cards["b"]
    card_b.b_toggle.invoke()
    assert ("toggle", "b") in seen
