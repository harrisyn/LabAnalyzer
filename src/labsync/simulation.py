"""Simulation mode: test the whole path to Serenity (or any destination) with made-up data.

How it is kept apart from real work
- Switching is protected: the GUI asks the user to type a word, the CLI asks the same or needs
  ``--yes``. The choice is kept in ``<home>/mode.json`` and only takes effect when LabSync starts,
  so one running process only ever sees one data space.
- A simulating LabSync uses ``<home>/simulation`` for its configuration, database, images, logs and
  exports, and its own credential store entries (service ``LabSync-Simulation``). Its database is
  stamped ``simulation``; a database stamped ``live`` (or the reverse) refuses to open. Simulated
  results therefore can't be retried or resent once simulation is turned off: normal mode never
  opens the file they are in.
- No analyzer port or DICOM port is opened while simulating, so a real instrument's results can't
  land in the simulation data space. The generators below feed the pipeline instead.
- Everything sent is marked: header ``X-LabSync-Simulation: true``, ``"simulated": true`` in JSON
  payloads, the HTEST security label in FHIR, processing ID ``T`` in HL7, ``SIM-`` sample, patient
  and accession numbers, and "SIMULATION" in DICOM patient names and descriptions.
"""

from __future__ import annotations

import copy
import getpass
import io
import json
import os
import random
import socket
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import paths

MODE_FILE = "mode.json"
CONFIRM_WORD = "SIMULATE"
ID_PREFIX = "SIM-"
SIM_PATIENT_NAME = ("SIMULATION", "TEST")  # family, given
SIM_AE_TITLE = "LABSYNC-SIM"


# ---------------------------------------------------------------------------
# The mode switch
# ---------------------------------------------------------------------------


def mode_path(home: Path | None = None) -> Path:
    return Path(home or paths.app_home()) / MODE_FILE


def read_mode(home: Path | None = None) -> dict[str, Any]:
    try:
        data = json.loads(mode_path(home).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def requested(home: Path | None = None) -> bool:
    """True when LabSync should start in simulation mode."""
    return read_mode(home).get("simulation") is True


def set_mode(on: bool, home: Path | None = None) -> None:
    """Record the mode for the next start. On the way in, prepare the simulation folder."""
    home = Path(home or paths.app_home())
    home.mkdir(parents=True, exist_ok=True)
    if on:
        prepare(home)
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    data = {"simulation": bool(on), "changed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "changed_by": user, "computer": socket.gethostname()}
    fd, tmp = tempfile.mkstemp(dir=str(home), prefix=".mode-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, mode_path(home))


def prepare(home: Path | None = None) -> Path:
    """Create the simulation folder. Its configuration starts as a copy of the real one (devices,
    destinations, the Serenity pairing), so the same delivery path is exercised; from then on
    the two are separate files, and changes made while simulating never touch the real settings."""
    from .config import (
        KEYRING_SERVICE,
        SIMULATION_KEYRING_SERVICE,
        ConfigManager,
        SecretStore,
        default_config,
    )

    home = Path(home or paths.app_home())
    sim = home / paths.SIMULATION_FOLDER
    sim.mkdir(parents=True, exist_ok=True)
    target = sim / "config.json"
    if target.exists():
        return sim
    real_path = home / "config.json"
    if real_path.exists():
        cfg = ConfigManager(real_path, SecretStore(service=KEYRING_SERVICE)).load()
    else:
        cfg = default_config()
    cfg = copy.deepcopy(cfg)
    base = str(cfg.get("instance_id") or "LABSYNC")
    cfg["instance_id"] = base if base.endswith("-SIM") else f"{base}-SIM"
    cfg["check_updates"] = False  # an update installs over the real copy; do that in normal mode
    ConfigManager(target, SecretStore(service=SIMULATION_KEYRING_SERVICE)).save(cfg)
    return sim


def relaunch_command(after_pid: int | None = None) -> list[str]:
    """How to start this LabSync again (after a mode switch)."""
    cmd = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "labsync"]
    if os.environ.get("LABSYNC_HOME"):
        cmd += ["--home", os.environ["LABSYNC_HOME"]]
    if after_pid:
        cmd += ["--after-pid", str(after_pid)]
    return cmd


# ---------------------------------------------------------------------------
# Lab results
# ---------------------------------------------------------------------------

# (code, units, low, high)
PANELS: dict[str, list[tuple[str, str, float, float]]] = {
    "Hematology": [("WBC", "10*3/uL", 4.0, 10.0), ("RBC", "10*6/uL", 4.2, 5.9), ("HGB", "g/dL", 12.0, 17.5),
                   ("HCT", "%", 36.0, 52.0), ("MCV", "fL", 80.0, 100.0), ("PLT", "10*3/uL", 150.0, 450.0)],
    "Chemistry": [("GLU", "mmol/L", 3.9, 6.1), ("CREA", "umol/L", 53, 115), ("UREA", "mmol/L", 2.5, 7.8),
                  ("ALT", "U/L", 7, 41), ("AST", "U/L", 8, 40), ("CHOL", "mmol/L", 2.5, 5.2)],
    "Immunoassay": [("TSH", "mIU/L", 0.4, 4.0), ("FT4", "pmol/L", 12.0, 22.0), ("PSA", "ng/mL", 0.1, 4.0),
                    ("FERR", "ng/mL", 30, 400)],
    "Coagulation": [("PT", "s", 11.0, 13.5), ("INR", "", 0.8, 1.2), ("APTT", "s", 25.0, 35.0),
                    ("FIB", "g/L", 2.0, 4.0)],
    "Urinalysis": [("SG", "", 1.005, 1.030), ("PH", "", 5.0, 8.0), ("PRO", "mg/dL", 0.1, 15.0),
                   ("GLU", "mg/dL", 0.1, 15.0)],
    "Point of care": [("Na", "mmol/L", 135, 145), ("K", "mmol/L", 3.5, 5.1), ("iCa", "mmol/L", 1.12, 1.32),
                      ("Lac", "mmol/L", 0.5, 2.2)],
    "Molecular": [("HIVVL", "copies/mL", 20, 1000)],
    "Blood gas": [("pH", "", 7.35, 7.45), ("pCO2", "mmHg", 35, 45), ("pO2", "mmHg", 80, 100),
                  ("HCO3", "mmol/L", 22, 26)],
    "HbA1c": [("HbA1c", "%", 4.0, 5.6)],
}

# Profiles whose protocol has no generator of its own are simulated with standard ASTM records.
GENERATED_PROTOCOLS = ("astm", "hl7", "poct1a")


def panel_for(category: str) -> list[tuple[str, str, float, float]]:
    """The tests for an instrument category; "Chemistry / Immunoassay" uses the first one listed."""
    return PANELS.get(category) or PANELS.get(category.split("/")[0].strip()) or PANELS["Chemistry"]


def new_id(kind: str = "", rng: random.Random | None = None) -> str:
    r = rng or random
    return f"{ID_PREFIX}{kind}{r.randint(100000, 999999)}"


def _value(lo: float, hi: float, abnormal: bool, rng: random.Random) -> tuple[str, str]:
    if abnormal:
        v = rng.choice((rng.uniform(lo * 0.6, lo * 0.95), rng.uniform(hi * 1.05, hi * 1.5)))
    else:
        v = rng.uniform(lo, hi)
    flag = "H" if v > hi else "L" if v < lo else "N"
    decimals = 3 if hi < 2 else 2 if hi < 10 else 1 if hi < 100 else 0
    return f"{v:.{decimals}f}", flag


def _astm_bytes(sample: str, patient: str, panel, rng: random.Random, abnormal_rate: float) -> bytes:
    from .protocols.astm.framing import ENQ, EOT, build_frames

    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    tests = "\\".join(f"^^^{code}" for code, *_ in panel)
    family, given = SIM_PATIENT_NAME
    recs = ["H|\\^&|||LabSync-Simulator^1||||||||LIS2-A2",
            f"P|1||{patient}||{family}^{given}||19800131|U",
            f"O|1|{sample}||{tests}|R|{ts}|{ts}||||N||||||||||||||F"]
    for i, (code, unit, lo, hi) in enumerate(panel, start=1):
        v, f = _value(lo, hi, rng.random() < abnormal_rate, rng)
        recs.append(f"R|{i}|^^^{code}|{v}|{unit}|{lo}-{hi}|{f}||F||||{ts}")
    recs.append("L|1|N")
    return bytes([ENQ]) + b"".join(build_frames(recs)) + bytes([EOT])


def _hl7_bytes(sample: str, patient: str, panel, rng: random.Random, abnormal_rate: float) -> bytes:
    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    family, given = SIM_PATIENT_NAME
    segs = [f"MSH|^~\\&|LabSync-Simulator|SIM|LabSync|LAB|{ts}||ORU^R01|{uuid.uuid4().hex[:12]}|T|2.5.1",
            f"PID|1||{patient}^^^^MR||{family}^{given}||19750412|U",
            f"OBR|1|{sample}|{sample}|PANEL^Simulated panel|R|{ts}|{ts}"]
    for i, (code, unit, lo, hi) in enumerate(panel, start=1):
        v, f = _value(lo, hi, rng.random() < abnormal_rate, rng)
        segs.append(f"OBX|{i}|NM|{code}^{code}||{v}|{unit}|{lo}-{hi}|{f}|||F|||{ts}")
    return b"\x0b" + "\r".join(segs).encode() + b"\r\x1c\r"


def _poct1a_bytes(sample: str, patient: str, panel, rng: random.Random, abnormal_rate: float) -> bytes:
    ts = datetime.now().astimezone().isoformat(timespec="seconds")

    def hdr(cid: int) -> str:
        return f'<HDR><HDR.control_id V="{cid}"/><HDR.version_id V="POCT1"/><HDR.creation_dttm V="{ts}"/></HDR>'

    obs = []
    for code, unit, lo, hi in panel:
        v, f = _value(lo, hi, rng.random() < abnormal_rate, rng)
        obs.append(f'<OBS><OBS.observation_id V="{code}"/><OBS.value V="{v}" U="{unit}"/>'
                   f'<OBS.normal_lo-hi_limit V="{lo}-{hi}"/><OBS.interpretation_cd V="{f}"/></OBS>')
    docs = [
        f'<HEL.R01>{hdr(1)}<DEV><DEV.device_id V="SIM-POC"/><DEV.vendor_id V="LabSync"/>'
        f'<DEV.model_id V="Simulator"/></DEV></HEL.R01>',
        f'<OBS.R01>{hdr(2)}<SVC><SVC.role_cd V="OBS"/><SVC.observation_dttm V="{ts}"/>'
        f'<PT><PT.patient_id V="{patient}"/>{"".join(obs)}</PT></SVC></OBS.R01>',
        f'<EOT.R01>{hdr(3)}<EOT><EOT.topic_cd V="OBS"/></EOT></EOT.R01>',
    ]
    return b"".join(b'<?xml version="1.0" encoding="UTF-8"?>' + d.encode() for d in docs)


_BUILDERS = {"astm": _astm_bytes, "hl7": _hl7_bytes, "poct1a": _poct1a_bytes}


def lab_messages(device: dict[str, Any], count: int = 1, *, sample_ids: list[str] | None = None,
                 patient_id: str = "", abnormal_rate: float = 0.2, seed: int | None = None) -> list:
    """Simulated transmissions from ``device`` (an entry of the configuration's ``devices``).

    The bytes are built in the device's protocol (ASTM, HL7 or POCT1-A; other protocols use ASTM)
    and run through LabSync's real parser, so what is stored and sent is exactly what an
    instrument's message would produce. Sample and patient IDs start with ``SIM-`` unless given."""
    from .devices.catalog import find_profile, merged_options
    from .protocols import parse_capture

    rng = random.Random(seed)
    profile = find_profile(device.get("profile", "")) or find_profile("generic_astm")
    protocol = profile.protocol if profile.protocol in GENERATED_PROTOCOLS else "astm"
    panel = panel_for(profile.category)
    options = merged_options(find_profile(f"generic_{protocol}"), None)
    options.pop("protocol", None)
    sample_ids = [s.strip() for s in (sample_ids or []) if s.strip()]
    out = []
    for n in range(max(1, int(count))):
        sample = sample_ids[n % len(sample_ids)] if sample_ids else new_id("", rng)
        patient = patient_id.strip() or new_id("P", rng)
        raw = _BUILDERS[protocol](sample, patient, panel, rng, abnormal_rate)
        messages, _ = parse_capture(protocol, raw, options)
        for msg in messages:
            if not msg.reports:
                continue
            msg.device_id = device.get("id", "simulator")
            msg.peer = "simulator"
            for report in msg.reports:
                # The parsers read these from different fields per protocol; make them certain
                report.specimen.id = sample
                report.patient.id = patient
                report.patient.name.family, report.patient.name.given = SIM_PATIENT_NAME
                report.comments = [*report.comments, "Simulated by LabSync (not a real patient result)"]
            out.append(msg)
    return out


# ---------------------------------------------------------------------------
# Imaging
# ---------------------------------------------------------------------------

MODALITIES: dict[str, tuple[str, str]] = {  # modality -> (SOP class, label)
    "CT": ("1.2.840.10008.5.1.4.1.1.2", "CT"),
    "MR": ("1.2.840.10008.5.1.4.1.1.4", "MRI"),
    "CR": ("1.2.840.10008.5.1.4.1.1.1", "X-ray (CR)"),
    "DX": ("1.2.840.10008.5.1.4.1.1.1.1", "X-ray (DX)"),
    "US": ("1.2.840.10008.5.1.4.1.1.6.1", "Ultrasound"),
    "MG": ("1.2.840.10008.5.1.4.1.1.1.2", "Mammography"),
}


def dicom_study(modality: str = "CT", images: int = 3, *, accession: str = "", patient_id: str = "",
                size: int = 64, seed: int | None = None) -> list[tuple[bytes, Any]]:
    """A small simulated study: [(DICOM Part 10 bytes, dataset)] with SIMULATION in the patient name
    and descriptions, and SIM- accession and patient numbers unless given."""
    import pydicom
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid

    rng = random.Random(seed)
    modality = modality.upper()
    if modality not in MODALITIES:
        raise ValueError(f"unknown modality {modality!r}; expected one of {', '.join(MODALITIES)}")
    sop_class, label = MODALITIES[modality]
    accession = accession.strip() or new_id("A", rng)
    patient_id = patient_id.strip() or new_id("P", rng)
    study_uid, series_uid = generate_uid(), generate_uid()
    now = datetime.now()
    out = []
    for n in range(1, max(1, int(images)) + 1):
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = sop_class
        meta.MediaStorageSOPInstanceUID = generate_uid()
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds = Dataset()
        ds.file_meta = meta
        ds.SOPClassUID = sop_class
        ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.AccessionNumber = accession[:16]
        ds.PatientID = patient_id[:64]
        ds.PatientName = "^".join(SIM_PATIENT_NAME)
        ds.PatientBirthDate = "19800131"
        ds.PatientSex = "O"
        ds.Modality = modality
        ds.StudyDate = ds.SeriesDate = ds.ContentDate = now.strftime("%Y%m%d")
        ds.StudyTime = ds.SeriesTime = ds.ContentTime = now.strftime("%H%M%S")
        ds.StudyDescription = f"SIMULATION {label} study"
        ds.SeriesDescription = f"SIMULATION {label} series"
        ds.ImageComments = "Simulated by LabSync - not a real patient image"
        ds.InstitutionName = "LabSync simulation"
        ds.StationName = "LABSYNC-SIM"
        ds.SeriesNumber = 1
        ds.InstanceNumber = n
        ds.Rows = ds.Columns = size
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.BitsAllocated = ds.BitsStored = 8
        ds.HighBit = 7
        ds.PixelRepresentation = 0
        shift = rng.randint(0, 255)
        ds.PixelData = bytes(((x + y + shift + n * 16) % 256) for y in range(size) for x in range(size))
        ds.is_little_endian = True
        ds.is_implicit_VR = False
        buf = io.BytesIO()
        pydicom.dcmwrite(buf, ds, write_like_original=False)
        out.append((buf.getvalue(), ds))
    return out


def banner_text() -> str:
    return ("SIMULATION MODE: test data only. Analyzers and imaging devices are not being received. "
            "Nothing made here is kept or sent once simulation is turned off.")


def started_at_text(home: Path | None = None) -> str:
    when = read_mode(home).get("changed_at")
    try:
        return datetime.fromisoformat(when).astimezone().strftime("%d %b %Y %H:%M") if when else ""
    except ValueError:
        return ""


__all__ = ["CONFIRM_WORD", "ID_PREFIX", "MODALITIES", "PANELS", "dicom_study", "lab_messages", "prepare",
           "read_mode", "relaunch_command", "requested", "set_mode"]
