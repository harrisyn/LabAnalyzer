"""Regression tests for gaps that only show up on real instruments and real servers.

Each test pins a failure mode found in the post-PR #10 audit: data the receiver rejects,
results acknowledged but never stored, duplicate sends, and outages handled item by item.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import socket
import sqlite3
import threading
import time

import pytest
from aiohttp import web

from labsync.config import ConfigManager, SecretStore, default_config, new_destination
from labsync.devices.catalog import MINDRAY_HL7
from labsync.engine import Engine, StorageError
from labsync.models import LabMessage, Observation, Report
from labsync.outbound import formats
from labsync.outbound.dispatcher import DestinationWorker
from labsync.outbound.senders import DeliveryError, HttpSender, MllpSender
from labsync.protocols.base import SessionContext
from labsync.protocols.hl7 import message as hl7
from labsync.protocols.hl7.handler import Hl7Handler, mllp_wrap
from labsync.storage.db import Database

from conftest import FakeLink


def _report(specimen="S1", value="5.5", dob="") -> Report:
    r = Report()
    r.specimen.id = specimen
    r.patient.id = "P1"
    r.patient.birth_date = dob
    r.observations = [Observation(code="GLU", value=value, units="mmol/L")]
    return r


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def http_server():
    calls: list[dict] = []
    state = {"status": 200, "delay": 0.0}

    async def results(request: web.Request):
        calls.append({"headers": dict(request.headers), "body": await request.json()})
        if state["delay"]:
            await asyncio.sleep(state["delay"])
        return web.json_response({"ok": True}, status=state["status"])

    app = web.Application()
    app.router.add_post("/results", results)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    yield f"http://127.0.0.1:{port}", calls, state
    await runner.cleanup()


# --------------------------------------------------------------------------- values the receiver rejects


@pytest.mark.parametrize("dob, expected", [
    ("", None), ("1980", None), ("00000000", None), ("1980-02-30", None),
    ("1985-07-04", "1985-07-04"), ("1985-07-04T12:00:00", "1985-07-04"),
])
def test_legacy_dob_is_a_date_or_null(dob, expected):
    body = formats.legacy_json(_report(dob=dob), {"received_at": "2026-12-07T10:00:00+00:00"})
    assert body["patient"]["dob"] == expected


@pytest.mark.parametrize("value", ["NaN", "nan", "inf", "-Infinity"])
def test_non_finite_values_never_become_json_nan(value):
    assert Observation(code="X", value=value).numeric_value is None
    body = formats.legacy_json(_report(value=value), {})
    text = json.dumps(body, default=str, allow_nan=False)  # raises if a NaN slipped through
    assert value in text


@pytest.mark.parametrize("value, expected", [
    ("5,4", 5.4), ("0,123", 0.123), ("12,50", 12.5), ("1.234", 1.234), ("<0,5", 0.5),
    ("1,234", None), ("250,000", None),  # thousands separator or decimal comma? never guess
])
def test_comma_values_are_not_misread(value, expected):
    got = Observation(code="X", value=value).numeric_value
    assert got == expected if expected is None else math.isclose(got, expected)


def test_hl7_time_zone_offset_is_kept():
    assert hl7.hl7_datetime("20261207101500+0100") == "2026-12-07T10:15:00+01:00"
    assert hl7.hl7_datetime("20261207101500.123-0500") == "2026-12-07T10:15:00-05:00"
    assert hl7.hl7_datetime("20261207101500") == "2026-12-07T10:15:00"
    assert hl7.hl7_datetime("19850704") == "1985-07-04"


# --------------------------------------------------------------------------- never ACK what was not stored


MINDRAY_ORU = "\r".join([
    "MSH|^~\\&|Mindray|BS-430|||20240301101010||ORU^R01|42|P|2.3.1||||0||ASCII|||",
    "PID|1||PAT77^^^^MR||OKAFOR^ADA^N||19850704|F",
    "OBR|1|S100|S100|^|N|20240301100000|20240301100500|||||||20240301100000|serum",
    "OBX|1|NM|GLU^Glucose^LN||7.8|mmol/L|3.9-6.1|H|||F||7.8|20240301101000||",
]) + "\r"


async def test_hl7_answers_ae_when_the_result_was_not_stored():
    async def broken_store(msg: LabMessage) -> None:
        raise StorageError("disk full")

    ctx = SessionContext(device_id="dev1", device_name="bs430", profile_id="mindray", options=MINDRAY_HL7,
                         on_message=broken_store, logger=logging.getLogger("labsync.test"))
    h = Hl7Handler(ctx)
    link = FakeLink()
    await h.connection_made(link)
    await h.data_received(mllp_wrap(MINDRAY_ORU))
    ack = hl7.parse(link.take().decode().strip("\x0b\x1c\r"))
    assert ack.first("MSA").get(1) == "AE"


async def test_engine_spools_a_message_the_database_refused(tmp_path):
    (tmp_path / "data").mkdir()
    db = Database(tmp_path / "data" / "labsync.db")
    engine = Engine(default_config(), db)
    db.close()  # every write now fails
    msg = LabMessage(device_id="dev/1", protocol="HL7", raw=b"MSH|raw", reports=[_report("S9")])
    with pytest.raises(StorageError):
        await engine._on_message(msg)
    (spooled,) = (tmp_path / "data" / "unsaved").iterdir()
    data = json.loads(spooled.read_text(encoding="utf-8"))
    assert data["raw_latin1"] == "MSH|raw" and data["reports"][0]["specimen"]["id"] == "S9"


def test_failed_begin_releases_the_write_lock(tmp_path):
    db = Database(tmp_path / "x.db")
    db._conn.close()
    with pytest.raises(sqlite3.ProgrammingError), db._tx():
        pass
    # Another thread (the GUI, an executor) must still get the lock; it used to stay held forever.
    got: list[bool] = []
    t = threading.Thread(target=lambda: got.append(db._lock.acquire(timeout=1)))
    t.start()
    t.join()
    assert got == [True]


# --------------------------------------------------------------------------- delivery behaviour


async def test_send_now_while_worker_drains_sends_each_result_once(tmp_path, http_server):
    base, calls, state = http_server
    state["delay"] = 0.2
    db = Database(tmp_path / "x.db")
    for i in range(3):
        db.store_message(LabMessage(device_id="d", protocol="astm", reports=[_report(f"S{i}")]), lambda r: ["d1"])
    w = DestinationWorker({**new_destination("http"), "id": "d1", "url": base + "/results"}, db,
                          lambda d: {}, lambda d: None)
    await asyncio.gather(w.drain(), w.drain())
    assert sorted(c["body"]["specimen"]["id"] for c in calls) == ["S0", "S1", "S2"]
    await w.sender.close()


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_destination_level_errors_keep_results_queued(tmp_path, http_server, status):
    base, calls, state = http_server
    state["status"] = status
    db = Database(tmp_path / "x.db")
    for i in range(3):
        db.store_message(LabMessage(device_id="d", protocol="astm", reports=[_report(f"S{i}")]), lambda r: ["d1"])
    w = DestinationWorker({**new_destination("http"), "id": "d1", "url": base + "/results"}, db,
                          lambda d: {}, lambda d: None)
    await w.drain()
    assert db.outbox_stats()["d1"] == {"pending": 3}  # none parked as failed
    assert len(calls) == 1  # and the batch stopped after the first refusal
    await w.sender.close()


async def test_empty_credential_holds_the_queue_instead_of_sending(http_server):
    base, calls, _ = http_server
    s = HttpSender({**new_destination("http"), "url": base + "/results",
                    "auth": {"method": "api_key", "header": "X-API-Key", "api_key": ""}})
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(), {})
    assert e.value.retryable and calls == []
    await s.close()


class _BrokenKeyring:
    def __init__(self):
        self.store = {}
        self.readable = True

    def get_password(self, svc, key):
        return self.store.get((svc, key)) if self.readable else None

    def set_password(self, svc, key, value):
        self.store[(svc, key)] = value

    def delete_password(self, svc, key):
        self.store.pop((svc, key), None)


def test_unreadable_secret_is_not_erased_from_the_config(tmp_path):
    path = tmp_path / "config.json"
    kr = _BrokenKeyring()
    secrets = SecretStore(enabled=False)
    secrets._kr = kr
    mgr = ConfigManager(path, secrets)
    cfg = mgr.load()
    cfg["destinations"] = [{**new_destination("http"), "id": "d1", "url": "https://x",
                            "auth": {"method": "api_key", "api_key": "s3cret"}}]
    mgr.save(cfg)
    kr.readable = False  # e.g. started under another Windows account
    other = ConfigManager(path, secrets)
    cfg2 = other.load()
    assert cfg2["destinations"][0]["auth"]["api_key"] == ""
    other.save(cfg2)  # the user saves some unrelated setting
    assert "__keyring__" in path.read_text()
    kr.readable = True
    assert ConfigManager(path, secrets).load()["destinations"][0]["auth"]["api_key"] == "s3cret"


async def test_mllp_ack_for_another_message_is_not_taken_as_success():
    async def lis(reader, writer):
        await reader.readuntil(b"\x1c\r")
        writer.write(b"\x0bMSH|^~\\&|LIS||||||ACK|1|P|2.5.1\rMSA|AA|SOMETHING-ELSE\r\x1c\r")
        await writer.drain()

    server = await asyncio.start_server(lis, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    s = MllpSender({**new_destination("hl7_mllp"), "host": "127.0.0.1", "port": port})
    with pytest.raises(DeliveryError) as e:
        await s.send(_report("M1"), {"device_name": "XN"})
    assert e.value.retryable and "does not match" in str(e.value)
    await s.close()
    server.close()


# --------------------------------------------------------------------------- core-api-v2 contract (legacy format)


def test_legacy_timestamps_fit_core_api_naive_column():
    """core-api-v2 stores ``timestamp`` in ``timestamp without time zone``; asyncpg answers a zone-aware
    value with "can't subtract offset-naive and offset-aware datetimes" (HTTP 400), the 3 Dec field error."""
    r = _report()
    r.observations.append(Observation(code="HGB", value="13", observed_at="2026-12-03T09:58:18+01:00"))
    body = formats.legacy_json(r, {"received_at": "2026-12-03T09:58:18.695+00:00"})
    from datetime import datetime

    for ts in [body["timestamp"], *(res["timestamp"] for res in body["results"])]:
        assert datetime.fromisoformat(ts).tzinfo is None, ts


async def test_legacy_result_without_sample_id_is_parked_without_sending(http_server):
    base, calls, _ = http_server
    s = HttpSender({**new_destination("http"), "url": base + "/results", "payload_format": "legacy"})
    with pytest.raises(DeliveryError) as e:
        await s.send(_report(specimen=""), {})
    assert not e.value.retryable and calls == []
    await s.close()


# --------------------------------------------------------------------------- charset, alerts, safe stop


def test_hl7_charset_follows_msh18():
    from labsync.protocols.hl7.handler import msh18_charset

    msg = "MSH|^~\\&|A|B|||20240301||ORU^R01|1|P|2.3.1||||0||8859/1|||\rPID|1||P1||MÜLLER^ANA\r"
    assert msh18_charset(msg.encode("latin-1")) == "8859/1"


async def test_hl7_latin1_name_survives_without_declared_charset():
    ctx = SessionContext(device_id="d", device_name="x", profile_id="p", options={},
                         on_message=None, logger=logging.getLogger("labsync.test"))
    got: list[LabMessage] = []

    async def keep(m: LabMessage) -> None:
        got.append(m)

    ctx.on_message = keep
    h = Hl7Handler(ctx)
    await h.connection_made(FakeLink())
    oru = MINDRAY_ORU.replace("OKAFOR^ADA", "MÜLLER^ANA").replace("|ASCII|||", "||||")
    await h.data_received(mllp_wrap(oru, "latin-1"))
    assert got[0].reports[0].patient.name.family == "MÜLLER"


async def test_alerts_for_failed_results_stalled_destination_and_silent_device(tmp_path):
    cfg = default_config()
    cfg["destinations"] = [{**new_destination("http"), "id": "d1", "name": "LIS", "url": "http://127.0.0.1:9/x"}]
    cfg["devices"] = [{"id": "dev1", "name": "XN", "profile": "generic_astm", "enabled": True,
                       "transport": {"type": "tcp_server", "host": "127.0.0.1", "port": _free_port()},
                       "options": {"silence_alert_minutes": 1}}]
    db = Database(tmp_path / "x.db")
    engine = Engine(cfg, db)
    await engine.start()
    try:
        alerts: list[str] = []
        db.store_message(LabMessage(device_id="dev1", protocol="astm", reports=[_report("A"), _report("B")]),
                         lambda r: ["d1"])
        with db._tx() as c:  # one parked as failed, one still waiting
            c.execute("UPDATE outbox SET status='failed' WHERE id=(SELECT MIN(id) FROM outbox)")
            c.execute("UPDATE outbox SET next_attempt_at='2999-01-01T00:00:00+00:00' WHERE status='pending'")
        w = engine.workers["d1"]
        w.last_error, w.error_since = "connection error: refused", time.monotonic() - 3600  # an hour ago
        engine._started_at = time.monotonic() - 3600  # silent for an hour
        engine.check_health()
        while not engine.events.empty():
            kind, data = engine.events.get_nowait()
            if kind == "alert":
                alerts.append(data)
        assert any("could not be delivered to LIS" in a for a in alerts)
        assert any("has not accepted results" in a for a in alerts)
        assert any("No results from XN" in a for a in alerts)
        engine.check_health()  # the same conditions are not reported again
        assert [k for k, _ in list(engine.events.queue) if k == "alert"] == []
    finally:
        await engine.stop()


async def test_stopping_a_worker_lets_the_send_in_flight_finish(tmp_path, http_server):
    base, calls, state = http_server
    state["delay"] = 0.5
    db = Database(tmp_path / "x.db")
    db.store_message(LabMessage(device_id="d", protocol="astm", reports=[_report()]), lambda r: ["d1"])
    w = DestinationWorker({**new_destination("http"), "id": "d1", "url": base + "/results"}, db,
                          lambda d: {}, lambda d: None)
    w.start()
    for _ in range(50):
        if calls:
            break
        await asyncio.sleep(0.02)
    await w.stop()
    assert db.outbox_stats()["d1"] == {"sent": 1}  # recorded, so it is never sent a second time


def test_legacy_marks_qc_runs():
    r = _report()
    r.is_qc = True
    assert formats.legacy_json(r, {})["patient"]["is_qc"] is True
