"""Protected simulation mode: its own data space, marked payloads, generators, and no resends in normal mode."""

from __future__ import annotations

import asyncio
import io
import json
import socket

import pydicom
import pytest

from dicom_helpers import KEY, FakeSerenity, free_port, wait_until
from labsync import app, paths, simulation
from labsync.config import (
    KEYRING_SERVICE,
    SIMULATION_KEYRING_SERVICE,
    ConfigManager,
    SecretStore,
    default_config,
    new_destination,
    new_device,
    new_imaging_destination,
)
from labsync.devices.catalog import PROFILES
from labsync.engine import Engine
from labsync.imaging import forwarder
from labsync.models import Observation, Report
from labsync.outbound import formats
from labsync.protocols.hl7 import message as hl7
from labsync.storage.db import LIVE, SIMULATION, Database, DataSpaceError


@pytest.fixture
def serenity():
    fake = FakeSerenity()
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    monkeypatch.setattr(forwarder, "RETRY_WAITS", [0.2])
    monkeypatch.setattr(forwarder, "HOLD_WAITS", [0.3])
    monkeypatch.setattr(forwarder, "PAUSE_WAITS", [0.3])


def paired(serenity, port: int | None = None) -> dict:
    cfg = default_config()
    cfg["plugins"]["serenity"].update(enabled=True, url=serenity.url, device_key=KEY)
    dev = new_device("sysmex_xn", port=port or free_port())
    dev["transport"]["host"] = "127.0.0.1"
    cfg["devices"] = [dev]
    cfg["destinations"] = [new_destination("serenity")]
    return cfg


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


# --------------------------------------------------------------------------- the switch and the data space


def test_mode_switch_prepares_a_separate_copy_and_leaves_real_settings_alone(tmp_path):
    home = paths.app_home()
    real = ConfigManager(home / "config.json", SecretStore(enabled=False))
    cfg = default_config()
    cfg["instance_id"] = "LAB-PC1"
    cfg["devices"] = [new_device("sysmex_xn", port=5100)]
    cfg["destinations"] = [new_destination("http", "LIS")]
    cfg["destinations"][0]["url"] = "https://lis.example.org/results"
    real.save(cfg)
    before = (home / "config.json").read_bytes()

    assert not simulation.requested(home)
    simulation.set_mode(True, home)
    assert simulation.requested(home)
    assert simulation.read_mode(home)["changed_at"]

    sim_cfg = json.loads((home / "simulation" / "config.json").read_text())
    assert sim_cfg["instance_id"] == "LAB-PC1-SIM"
    assert sim_cfg["devices"][0]["profile"] == "sysmex_xn"
    assert sim_cfg["destinations"][0]["url"] == "https://lis.example.org/results"
    assert sim_cfg["check_updates"] is False
    # Changing the simulation copy never touches the real settings
    sim_cfg["destinations"][0]["url"] = "https://test.example.org/results"
    (home / "simulation" / "config.json").write_text(json.dumps(sim_cfg))
    simulation.set_mode(False, home)
    simulation.set_mode(True, home)  # an existing simulation copy is kept, not replaced
    assert "test.example.org" in (home / "simulation" / "config.json").read_text()
    assert (home / "config.json").read_bytes() == before
    simulation.set_mode(False, home)
    assert not simulation.requested(home)


def test_paths_and_credentials_follow_the_mode():
    home = paths.app_home()
    assert paths.config_file() == home / "config.json"
    assert SecretStore(enabled=False).service == KEYRING_SERVICE
    paths.set_simulation(True)
    sim = home / "simulation"
    assert paths.config_file() == sim / "config.json"
    assert paths.database_file() == sim / "data" / "labsync.db"
    assert paths.log_dir() == sim / "logs"
    assert paths.export_dir() == sim / "exports"
    assert paths.app_home() == home  # the single-instance lock and mode switch stay in the main folder
    assert SecretStore(enabled=False).service == SIMULATION_KEYRING_SERVICE


def test_databases_refuse_the_other_data_space(tmp_path):
    live = tmp_path / "live.db"
    Database(live).close()
    with pytest.raises(DataSpaceError):
        Database(live, data_space=SIMULATION)
    sim = tmp_path / "sim.db"
    Database(sim, data_space=SIMULATION).close()
    with pytest.raises(DataSpaceError):
        Database(sim)  # normal mode can never open, retry or resend simulated results
    Database(sim, data_space=SIMULATION).close()

    # A database from before this change (never stamped) that holds results is real data
    import sqlite3

    old = tmp_path / "old.db"
    Database(old).close()
    con = sqlite3.connect(old)
    con.execute("DELETE FROM labsync_meta")
    con.execute("INSERT INTO messages (device_id, protocol, message_type, received_at) VALUES ('d', 'astm', 'r', 'x')")
    con.commit()
    con.close()
    with pytest.raises(DataSpaceError):
        Database(old, data_space=SIMULATION)
    db = Database(old)
    assert db.data_space == LIVE
    db.close()


def test_cli_switch_needs_confirmation(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda *_: "yes")  # not the word
    assert app.main(["simulation", "on"]) == 1
    assert not simulation.requested()
    monkeypatch.setattr("builtins.input", lambda *_: simulation.CONFIRM_WORD)
    assert app.main(["simulation", "on"]) == 0
    assert simulation.requested()
    assert app.main(["simulation", "status"]) == 0
    assert "ON" in capsys.readouterr().out
    assert paths.simulation_active()  # the process picks its data space from the switch at start-up
    assert app.main(["simulation", "off", "--yes"]) == 0
    assert not simulation.requested()
    app.main(["simulation", "status"])
    assert not paths.simulation_active()


def test_relaunch_command_waits_for_the_old_copy(monkeypatch):
    cmd = simulation.relaunch_command(1234)
    assert cmd[-2:] == ["--after-pid", "1234"]
    assert "--home" in cmd  # tests run with LABSYNC_HOME set


# --------------------------------------------------------------------------- marked payloads


def _report() -> Report:
    r = Report()
    r.specimen.id = "SIM-1"
    r.patient.id = "SIM-P1"
    r.observations = [Observation(code="GLU", value="5.1", units="mmol/L", sequence=1)]
    return r


def test_payloads_are_marked_only_in_simulation():
    live = {"instance_id": "X", "received_at": "2026-12-08T10:00:00"}
    sim = {**live, "simulated": True}
    r = _report()
    assert "simulated" not in formats.labsync_json(r, live)
    assert formats.labsync_json(r, sim)["simulated"] is True
    legacy = formats.legacy_json(r, sim)
    assert legacy["simulated"] is True and legacy["patient"]["simulated"] is True
    assert "simulated" not in formats.legacy_json(r, live)["patient"]
    bundle = formats.fhir_bundle(r, sim)
    assert all(e["resource"]["meta"]["security"][0]["code"] == "HTEST" for e in bundle["entry"])
    assert all("meta" not in e["resource"] for e in formats.fhir_bundle(r, live)["entry"])
    assert hl7.parse(hl7.report_to_oru(r, simulated=True)).msh.get(11) == "T"
    assert hl7.parse(hl7.report_to_oru(r)).msh.get(11) == "P"


# --------------------------------------------------------------------------- generators


def test_every_instrument_profile_has_a_simulated_message():
    for p in PROFILES:
        msgs = simulation.lab_messages({"id": "d1", "name": "x", "profile": p.id}, 2, seed=7)
        assert len(msgs) == 2, p.id
        for m in msgs:
            assert m.device_id == "d1" and m.raw
            r = m.reports[0]
            assert r.specimen.id.startswith("SIM-") and r.patient.id.startswith("SIM-P"), p.id
            assert r.patient.name.family == "SIMULATION" and r.observations, p.id
    chosen = simulation.lab_messages({"id": "d1", "profile": "mindray_bs_hl7"}, 3, sample_ids=["T100", "T200"])
    assert [m.reports[0].specimen.id for m in chosen] == ["T100", "T200", "T100"]
    assert chosen[0].protocol.lower() == "hl7"


def test_simulated_dicom_study_is_readable_and_marked():
    items = simulation.dicom_study("US", 2, accession="ACC1")
    assert len(items) == 2
    raw, ds = items[0]
    back = pydicom.dcmread(io.BytesIO(raw))
    assert back.AccessionNumber == "ACC1" and back.Modality == "US"
    assert "SIMULATION" in str(back.PatientName) and "SIMULATION" in back.StudyDescription
    assert back.StudyInstanceUID == items[1][1].StudyInstanceUID
    assert simulation.dicom_study("CT", 1)[0][1].AccessionNumber.startswith("SIM-")
    with pytest.raises(ValueError):
        simulation.dicom_study("XX")


# --------------------------------------------------------------------------- end to end


async def test_simulated_results_go_to_serenity_marked_and_no_port_is_opened(tmp_path, serenity):
    port = free_port()
    cfg = paired(serenity, port)
    engine = Engine(cfg, Database(tmp_path / "sim.db", data_space=SIMULATION))
    assert engine.simulation
    await engine.start()
    try:
        await asyncio.sleep(0.3)
        assert not engine.runners and not port_open(port)  # a real analyzer can't land here
        dev = cfg["devices"][0]
        for m in await asyncio.to_thread(simulation.lab_messages, dev, 2):
            await engine.inject(m, dev)
        # A model that isn't a configured instrument
        extra = {"id": "sim-mindray_bs_hl7", "name": "Simulated Mindray", "profile": "mindray_bs_hl7"}
        for m in await asyncio.to_thread(simulation.lab_messages, extra, 1):
            await engine.inject(m, extra)
        assert await asyncio.to_thread(wait_until, lambda: len(serenity.lab_results) == 3)
        bodies = [r["body"] for r in serenity.lab_results]
        assert all(b["simulated"] and b["patient"]["simulated"] for b in bodies)
        assert all(b["patient"]["sample_id"].startswith("SIM-") for b in bodies)
        assert bodies[2]["analyzer_type"]  # the simulated model is named
        posts = [h for h in serenity.headers if h["path"].endswith("/lab-results")]
        assert posts and all(h.get("x-labsync-simulation") == "true" for h in posts)
    finally:
        await engine.stop()
        engine.db.close()


async def test_live_engine_refuses_simulated_data(tmp_path):
    engine = Engine(default_config(), Database(tmp_path / "live.db"))
    msg = (await asyncio.to_thread(simulation.lab_messages, {"id": "d", "profile": "generic_astm"}))[0]
    with pytest.raises(RuntimeError):
        await engine.inject(msg)
    with pytest.raises(RuntimeError):
        await engine.inject_images(simulation.dicom_study("CT", 1))
    engine.db.close()


async def test_simulated_results_are_never_resent_in_normal_mode(tmp_path, serenity):
    """Results that failed during simulation stay behind when simulation is turned off: normal mode
    opens its own database, and Retry failed there finds nothing to send."""
    home = paths.app_home()
    cfg = paired(serenity)
    ConfigManager(home / "config.json", SecretStore(enabled=False)).save(cfg)
    simulation.set_mode(True, home)
    paths.set_simulation(True)
    serenity.status_override = 400  # Serenity refuses: results are parked as failed
    sim_db = Database(paths.database_file(), data_space=SIMULATION)
    sim_cfg = ConfigManager(paths.config_file(), SecretStore(enabled=False)).load()
    engine = Engine(sim_cfg, sim_db)
    await engine.start()
    try:
        dev = sim_cfg["devices"][0]
        for m in await asyncio.to_thread(simulation.lab_messages, dev, 2):
            await engine.inject(m, dev)
        dest_id = sim_cfg["destinations"][0]["id"]
        assert await asyncio.to_thread(wait_until, lambda: engine.destination_status()[dest_id]["failed"] == 2)
    finally:
        await engine.stop()
        sim_db.close()
    sim_path = paths.database_file()

    # Simulation off: a normal start
    simulation.set_mode(False, home)
    paths.set_simulation(app.simulation.requested())
    assert not paths.simulation_active()
    serenity.status_override = None
    serenity.lab_results.clear()
    db = app.open_database()
    assert db.path != str(sim_path)
    live_cfg = ConfigManager(paths.config_file(), SecretStore(enabled=False)).load()
    engine = Engine(live_cfg, db)
    assert not engine.simulation
    await engine.start()
    try:
        assert await engine.retry_failed() == 0
        await asyncio.sleep(1.0)
        assert serenity.lab_results == []
        assert db.query("SELECT COUNT(*) AS n FROM reports")[0]["n"] == 0
    finally:
        await engine.stop()
        db.close()
    with pytest.raises(DataSpaceError):
        Database(sim_path)  # even pointed straight at it, normal mode won't read simulated results


async def test_simulated_images_go_to_serenity_marked(tmp_path, serenity):
    paths.set_simulation(True)
    cfg = paired(serenity)
    dicom_port = free_port()
    cfg["imaging"].update(enabled=True, port=dicom_port, min_free_disk_mb=1,
                          destinations=[new_imaging_destination("serenity")])
    engine = Engine(cfg, Database(paths.database_file(), data_space=SIMULATION))
    await engine.start()
    try:
        assert engine.imaging_on
        await asyncio.sleep(0.3)
        assert not port_open(dicom_port)  # no DICOM listener while simulating
        n = await engine.inject_images(simulation.dicom_study("CT", 3, accession="OK-SIM1"))
        assert n == 3
        assert await asyncio.to_thread(wait_until, lambda: len(serenity.received) == 3)
        posts = [h for h in serenity.headers if h["path"].endswith("/dicom/instances")]
        assert posts and all(h.get("x-labsync-simulation") == "true" for h in posts)
        ds = pydicom.dcmread(io.BytesIO(serenity.received[0]["bytes"]))
        assert "SIMULATION" in str(ds.PatientName)
    finally:
        await engine.stop()
        engine.db.close()
