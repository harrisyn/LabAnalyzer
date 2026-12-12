"""Payload formats for outbound destinations."""

from __future__ import annotations

import base64
import csv
import io
from datetime import date, datetime
from typing import Any

from .. import __version__
from ..models import Report

SCHEMA = "labsync.result.v1"

# Header on every request LabSync sends while in simulation mode; the payloads carry "simulated": true too.
SIMULATION_HEADER = "X-LabSync-Simulation"
# FHIR security label for test data (HL7 v3 ActReason HTEST, "test health data").
TEST_DATA_TAG = {"system": "http://terminology.hl7.org/CodeSystem/v3-ActReason", "code": "HTEST",
                 "display": "test health data"}


def simulated(ctx: dict[str, Any]) -> bool:
    return bool(ctx.get("simulated"))


def aware_ts(value: Any) -> str:
    """Return an ISO 8601 date-time that always carries a UTC offset.

    Instruments send local clock times with no zone (ASTM/HL7 ``YYYYMMDDHHMMSS``), which the
    parsers keep as naive ISO strings. The LabSync JSON and FHIR formats promise an unambiguous
    instant (FHIR requires the offset whenever a time is present), so a naive time is read as
    this computer's local time and given its offset. The legacy format does the opposite (see
    ``local_naive_ts``). Dates without a time and text that is not a date are returned
    unchanged; an empty value stays empty."""
    if value in (None, ""):
        return ""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if "T" not in text and " " not in text:
            return text  # a bare date (or not a date at all): nothing to anchor
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive = local wall-clock time
    return dt.isoformat()


def iso_date_or_none(value: Any) -> str | None:
    """A calendar date as ``YYYY-MM-DD``, or ``None``.

    Instruments send birth dates that are empty, partial ("1980"), placeholders ("00000000") or
    full time stamps. A receiver with a ``date`` column rejects anything but a real date (an empty
    string included), which fails the whole result, so send null rather than pass them through."""
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def local_naive_ts(value: Any) -> str:
    """A full date-time as this computer's local wall-clock time with no offset, the way 1.x sent it.

    The 1.x receiver (core-api-v2 ``lab_analyzer_results``) stores the top-level ``timestamp`` in a
    PostgreSQL ``timestamp without time zone`` column. asyncpg refuses a zone-aware value there
    ("can't subtract offset-naive and offset-aware datetimes", answered as HTTP 400), so the legacy
    payload must never carry an offset. A time that has one is converted to local time first."""
    out = aware_ts(value)
    if not out or ("T" not in out and " " not in out):
        return ""
    try:
        dt = datetime.fromisoformat(out)
    except ValueError:
        return ""
    return dt.astimezone().replace(tzinfo=None).isoformat()


def _clean(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v not in ("", None, [], {})}


def correction_block(report: Report, naive_times: bool = False) -> dict[str, Any] | None:
    """What a receiver needs to apply a correction made in LabSync, or None for an uncorrected result.

    ``supersedes`` is the idempotency key the previous revision was sent with, so a receiver can find
    the row it already stored (under the old specimen/patient) and retract or replace it."""
    if not report.revision:
        return None
    c = report.correction or {}
    prev = c.get("previous") or {}
    when = c.get("corrected_at", "")
    return _clean({
        "revision": report.revision,
        "corrected_at": local_naive_ts(when) if naive_times else aware_ts(when),
        "corrected_by": c.get("corrected_by", ""),
        "reason": c.get("reason", ""),
        "supersedes": prev.get("delivery_key", ""),
        "previous_sample_id": prev.get("specimen_id", ""),
        "previous_patient_id": prev.get("patient_id", ""),
        "previous_patient_name": prev.get("patient_name", ""),
        "changes": c.get("changes") or [],
    })


def labsync_json(report: Report, ctx: dict[str, Any], include_attachments: bool = False) -> dict[str, Any]:
    p, s = report.patient, report.specimen
    out: dict[str, Any] = {
        "schema": SCHEMA,
        "id": report.id,
        "instance_id": ctx.get("instance_id", ""),
        "source": {"app": "LabSync", "version": __version__},
        "device": _clean({
            "id": ctx.get("device_id"), "name": ctx.get("device_name"), "profile": ctx.get("profile"),
            "vendor": ctx.get("vendor"), "model": ctx.get("model"), "protocol": ctx.get("protocol"),
        }),
        "received_at": aware_ts(ctx.get("received_at")),
        "is_qc": report.is_qc,
        "patient": _clean({
            "id": p.id, "alternate_ids": p.alternate_ids,
            "name": _clean({"family": p.name.family, "given": p.name.given, "middle": p.name.middle}),
            "full_name": p.name.full, "birth_date": p.birth_date, "sex": p.sex, "physician": p.physician,
            "location": p.location,
        }) or None,
        "specimen": _clean({
            "id": s.id, "instrument_specimen_id": s.instrument_specimen_id, "type": s.type,
            "collected_at": aware_ts(s.collected_at), "priority": s.priority, "rack": s.rack, "position": s.position,
            "requested_tests": s.requested_tests,
        }),
        "results": [
            _clean({
                "sequence": o.sequence, "code": o.code, "name": o.name, "value": o.value,
                "numeric_value": o.numeric_value, "units": o.units, "reference_range": o.reference_range,
                "flags": o.flags, "abnormal": o.abnormal, "status": o.status, "observed_at": aware_ts(o.observed_at),
                "instrument": o.instrument, "comments": o.comments,
            })
            for o in report.observations
        ],
        "comments": report.comments,
    }
    if simulated(ctx):
        out["simulated"] = True
    correction = correction_block(report)
    if correction:
        out["revision"] = report.revision
        out["correction"] = correction
    if report.is_qc and report.qc_info:
        out["qc"] = report.qc_info
    if include_attachments and report.attachments:
        out["attachments"] = [
            {"name": a.name, "mime": a.mime, "data_base64": base64.b64encode(a.data).decode()} for a in report.attachments
        ]
    return out


def legacy_json(report: Report, ctx: dict[str, Any]) -> dict[str, Any]:
    """The exact payload shape LabSync 1.x posted, for servers already integrated with it."""
    p, s = report.patient, report.specimen
    results = []
    for o in report.observations:
        num = o.numeric_value
        results.append({
            "id": o.sequence,
            "test_code": o.code,
            "value": num if num is not None and not o.value.strip().startswith(("<", ">")) else o.value,
            "unit": o.units,
            "flags": ",".join(o.flags),
            # A full local date-time with no offset, as 1.x sent it; a bare date falls back to the received time.
            "timestamp": local_naive_ts(o.observed_at) or local_naive_ts(ctx.get("received_at")),
            "sequence": str(o.sequence),
        })
    out = {
        "instance_id": ctx.get("instance_id", ""),
        "analyzer_type": ctx.get("legacy_analyzer_type") or ctx.get("model") or ctx.get("device_name", ""),
        # Naive local time (the server column has no time zone). The time LabSync received the result,
        # not the time of this attempt: the server shows the newest row per sample by this value, so a
        # delayed retry of an earlier run must not overtake a rerun that was delivered first.
        # A correction carries the time it was made instead, so it is the newest row for its sample and
        # its values win over the ones sent before it (the server takes the newest value per test).
        "timestamp": (local_naive_ts((report.correction or {}).get("corrected_at")) if report.revision else "")
        or local_naive_ts(ctx.get("received_at")) or datetime.now().isoformat(),
        "patient": {
            "db_id": ctx.get("report_db_id"),
            "patient_id": p.id or s.id,
            "sample_id": s.id,
            "name": p.name.full,
            "dob": iso_date_or_none(p.birth_date),  # 1.x sent null when unknown, never ""
            "sex": p.sex,
            "physician": p.physician,
            # core-api-v2 reads this to keep QC runs off patients' orders; older servers ignore it.
            "is_qc": report.is_qc,
        },
        "results": results,
    }
    if simulated(ctx):
        # Top level for receivers that read it, and inside patient (stored as JSON by core-api-v2) so the
        # stored row still says so where the receiver drops fields it does not know.
        out["simulated"] = True
        out["patient"]["simulated"] = True
    correction = correction_block(report, naive_times=True)
    if correction:
        # Inside patient as well: core-api-v2 stores that object as JSON and drops unknown top-level fields.
        out["correction"] = correction
        out["patient"]["correction"] = correction
    return out


def fhir_bundle(report: Report, ctx: dict[str, Any]) -> dict[str, Any]:
    """FHIR R4 transaction: Patient (conditional), Specimen, Observations and a DiagnosticReport."""
    p, s = report.patient, report.specimen
    system = ctx.get("identifier_system") or "urn:labsync:mrn"
    specimen_system = ctx.get("specimen_system") or "urn:labsync:specimen"
    code_system = ctx.get("code_system") or f"urn:labsync:device:{ctx.get('profile') or 'generic'}"
    entries: list[dict[str, Any]] = []
    patient_ref = None
    if p.id:
        patient_ref = f"urn:uuid:{report.id[:8]}-0000-4000-8000-{report.id[-12:]}"
        res: dict[str, Any] = {"resourceType": "Patient", "identifier": [{"system": system, "value": p.id}]}
        if p.name:
            res["name"] = [_clean({"family": p.name.family, "given": [g for g in (p.name.given, p.name.middle) if g]})]
        if p.sex:
            res["gender"] = {"M": "male", "F": "female", "O": "other"}.get(p.sex, "unknown")
        if len(p.birth_date) == 10:
            res["birthDate"] = p.birth_date
        entries.append({"fullUrl": patient_ref, "resource": res,
                        "request": {"method": "POST", "url": "Patient", "ifNoneExist": f"identifier={system}|{p.id}"}})
    specimen_ref = f"urn:uuid:{report.id[:8]}-0000-4000-9000-{report.id[-12:]}"
    spec: dict[str, Any] = {"resourceType": "Specimen", "identifier": [{"system": specimen_system, "value": s.id}]}
    if patient_ref:
        spec["subject"] = {"reference": patient_ref}
    if s.type:
        spec["type"] = {"text": s.type}
    if s.collected_at:
        spec["collection"] = {"collectedDateTime": aware_ts(s.collected_at)}
    if s.id:
        entries.append({"fullUrl": specimen_ref, "resource": spec,
                        "request": {"method": "POST", "url": "Specimen",
                                    "ifNoneExist": f"identifier={specimen_system}|{s.id}"}})
    obs_refs = []
    for i, o in enumerate(report.observations):
        ref = f"urn:uuid:{report.id[:8]}-{i:04x}-4000-a000-{report.id[-12:]}"
        obs_refs.append({"reference": ref})
        res = {
            "resourceType": "Observation",
            "status": {"P": "preliminary", "C": "corrected", "X": "cancelled"}.get(o.status, "final"),
            "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category",
                                      "code": "laboratory"}]}],
            "code": {"coding": [_clean({"system": code_system, "code": o.code, "display": o.name})], "text": o.name or o.code},
            "device": {"display": ctx.get("device_name", "")},
        }
        if patient_ref:
            res["subject"] = {"reference": patient_ref}
        if s.id:
            res["specimen"] = {"reference": specimen_ref}
        if o.observed_at:
            res["effectiveDateTime"] = aware_ts(o.observed_at)
        num = o.numeric_value
        if num is not None and not o.value.strip().startswith(("<", ">")):
            res["valueQuantity"] = _clean({"value": num, "unit": o.units})
        else:
            res["valueString"] = o.value
        if o.reference_range:
            res["referenceRange"] = [{"text": o.reference_range}]
        if o.flags:
            res["interpretation"] = [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation",
                                                  "code": f}]} for f in o.flags if f]
        if o.comments:
            res["note"] = [{"text": c} for c in o.comments]
        entries.append({"fullUrl": ref, "resource": res, "request": {"method": "POST", "url": "Observation"}})
    dr: dict[str, Any] = {
        "resourceType": "DiagnosticReport",
        "status": "corrected" if report.revision else "final",
        # A correction is a new DiagnosticReport (its own identifier, so ifNoneExist doesn't swallow it)
        # that names the one it replaces in a note.
        "identifier": [{"system": "urn:labsync:report", "value": report.delivery_key}],
        "code": {"text": ", ".join(s.requested_tests) or ctx.get("device_name") or "Laboratory results"},
        "issued": aware_ts(ctx.get("received_at")),
        "result": obs_refs,
    }
    if patient_ref:
        dr["subject"] = {"reference": patient_ref}
    if s.id:
        dr["specimen"] = [{"reference": specimen_ref}]
    correction = correction_block(report)
    if correction:
        dr["conclusion"] = (f"Correction {report.revision} of report {correction.get('supersedes', report.id)}: "
                            f"{correction.get('reason', '')}")
    entries.append({"resource": dr, "request": {"method": "POST", "url": "DiagnosticReport",
                                                 "ifNoneExist": f"identifier=urn:labsync:report|{report.delivery_key}"}})
    if simulated(ctx):
        for entry in entries:
            entry["resource"].setdefault("meta", {}).setdefault("security", []).append(dict(TEST_DATA_TAG))
    return {"resourceType": "Bundle", "type": "transaction", "entry": entries}


def csv_rows(report: Report, ctx: dict[str, Any]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["received_at", "device", "specimen_id", "patient_id", "patient_name", "code", "name", "value",
                "units", "reference_range", "flags", "status", "observed_at"])
    for o in report.observations:
        w.writerow([ctx.get("received_at"), ctx.get("device_name"), report.specimen.id, report.patient.id,
                    report.patient.name.full, o.code, o.name, o.value, o.units, o.reference_range, " ".join(o.flags),
                    o.status, aware_ts(o.observed_at)])
    return buf.getvalue()
