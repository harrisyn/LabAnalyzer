"""SQLite storage: raw message audit trail, normalised results and the delivery outbox.

Design notes
- Every inbound transmission is stored verbatim (``messages.raw``) before
  anything else happens, so nothing an instrument sends is ever lost, even if
  parsing or delivery fails. Messages can be re-parsed later.
- Results are written together with their outbox rows in one transaction
  (transactional outbox), so a crash can never leave a stored result that is
  silently never delivered.
- WAL journal mode lets the GUI read while the engine writes.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..models import Attachment, LabMessage, Observation, Patient, PersonName, Report, Specimen

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    device_id TEXT NOT NULL,
    direction TEXT NOT NULL DEFAULT 'in',
    protocol TEXT NOT NULL,
    message_type TEXT NOT NULL,
    control_id TEXT,
    sender TEXT,
    peer TEXT,
    received_at TEXT NOT NULL,
    raw BLOB,
    report_count INTEGER NOT NULL DEFAULT 0,
    warnings TEXT,
    meta TEXT
);
CREATE INDEX IF NOT EXISTS ix_messages_received ON messages(received_at);
CREATE INDEX IF NOT EXISTS ix_messages_device ON messages(device_id, received_at);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    uuid TEXT NOT NULL UNIQUE,
    message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
    device_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    specimen_id TEXT,
    patient_id TEXT,
    patient_name TEXT,
    is_qc INTEGER NOT NULL DEFAULT 0,
    observation_count INTEGER NOT NULL DEFAULT 0,
    abnormal_count INTEGER NOT NULL DEFAULT 0,
    report_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_reports_received ON reports(received_at);
CREATE INDEX IF NOT EXISTS ix_reports_specimen ON reports(specimen_id);
CREATE INDEX IF NOT EXISTS ix_reports_patient ON reports(patient_id);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    seq INTEGER,
    code TEXT,
    name TEXT,
    value TEXT,
    value_num REAL,
    units TEXT,
    reference_range TEXT,
    flags TEXT,
    status TEXT,
    observed_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_obs_report ON observations(report_id);
CREATE INDEX IF NOT EXISTS ix_obs_code ON observations(code);

CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    name TEXT,
    mime TEXT,
    data BLOB
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    destination_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    last_error TEXT,
    response_code INTEGER,
    sent_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(report_id, destination_id)
);
CREATE INDEX IF NOT EXISTS ix_outbox_due ON outbox(destination_id, status, next_attempt_at);
CREATE INDEX IF NOT EXISTS ix_outbox_status ON outbox(status, last_attempt_at);
CREATE INDEX IF NOT EXISTS ix_reports_device ON reports(device_id, received_at);

CREATE TABLE IF NOT EXISTS labsync_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Audit trail of corrections made in LabSync (wrong patient, specimen or value entered on the instrument).
-- Never updated or deleted by LabSync; removed only with the result itself (retention purge, Clear synced).
CREATE TABLE IF NOT EXISTS report_corrections (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    corrected_at TEXT NOT NULL,
    corrected_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    changes TEXT NOT NULL,
    previous_json TEXT NOT NULL,
    resent_to TEXT
);
CREATE INDEX IF NOT EXISTS ix_corrections_report ON report_corrections(report_id, revision);
"""

# Columns added after the first release. Added in place on start-up (ALTER TABLE ... ADD COLUMN is
# instant in SQLite) and only when missing, so opening an older or a newer database is always safe.
ADDED_COLUMNS = (
    ("reports", "revision", "INTEGER NOT NULL DEFAULT 0"),
    ("reports", "corrected_at", "TEXT"),
    ("outbox", "sent_revision", "INTEGER"),
)

# What a correction may change (see Database.correct_report).
PATIENT_FIELDS = ("id", "family", "given", "birth_date", "sex")
OBSERVATION_FIELDS = ("value", "units", "flags")


class CorrectionError(ValueError):
    """A correction that cannot be saved (nothing changed, no reason given, result gone...)."""

LIVE = "live"
SIMULATION = "simulation"
DATA_SPACES = (LIVE, SIMULATION)


class DataSpaceError(RuntimeError):
    """A database was opened from the wrong data space (simulation data in normal mode, or the reverse)."""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="milliseconds")


def report_from_json(data: dict[str, Any]) -> Report:
    p = data.get("patient") or {}
    s = data.get("specimen") or {}
    patient = Patient(**{**p, "name": PersonName(**(p.get("name") or {}))})
    return Report(
        id=data["id"],
        patient=patient,
        specimen=Specimen(**s),
        observations=[Observation(**o) for o in data.get("observations", [])],
        comments=list(data.get("comments", [])),
        is_qc=bool(data.get("is_qc")),
        qc_info=dict(data.get("qc_info") or {}),
        revision=int(data.get("revision") or 0),
        correction=dict(data.get("correction") or {}),
    )


class Database:
    """``data_space`` is ``"live"`` or ``"simulation"``. It is written into the file the first time
    it is opened and checked every time after, so simulated results can never be read, retried or
    resent by a LabSync in normal mode (and real results never by one that is simulating), even if
    a file is copied or a folder setting goes wrong."""

    def __init__(self, path: Path | str, data_space: str = LIVE):
        if data_space not in DATA_SPACES:
            raise ValueError(f"unknown data space {data_space!r}")
        self.path = str(path)
        self.data_space = data_space
        self._lock = threading.RLock()
        self._local = threading.local()
        self._readers: list[sqlite3.Connection] = []
        self._readers_lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._add_columns()
            self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            try:
                self._claim_data_space()
            except Exception:
                self._conn.close()
                raise

    def _add_columns(self) -> None:
        for table, column, decl in ADDED_COLUMNS:
            have = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                try:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
                except sqlite3.OperationalError as exc:  # another process added it a moment ago
                    if "duplicate column" not in str(exc).lower():
                        raise

    def _claim_data_space(self) -> None:
        row = self._conn.execute("SELECT value FROM labsync_meta WHERE key='data_space'").fetchone()
        if row is None:
            if self.data_space == SIMULATION and self._conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone():
                # A file that already holds results but was never marked is a normal-mode database
                raise DataSpaceError(f"{self.path} holds real results; it cannot be used for simulation")
            self._conn.execute("INSERT INTO labsync_meta (key, value) VALUES ('data_space', ?)", (self.data_space,))
        elif row["value"] != self.data_space:
            raise DataSpaceError(f"{self.path} belongs to the {row['value']} data space, not {self.data_space}; "
                                 "simulated and real results are never mixed")

    def close(self) -> None:
        with self._lock:
            self._conn.close()
        with self._readers_lock:
            for conn in self._readers:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._readers.clear()

    def _reader(self) -> sqlite3.Connection | None:
        """A read-only connection for the calling thread (file databases only).

        In WAL mode readers never wait for the writer, so the window can refresh its lists while
        the engine is storing a large message, instead of queueing behind the write lock."""
        if self.path == ":memory:":
            return None
        conn = getattr(self._local, "reader", None)
        if conn is None:
            conn = sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False,
                                   isolation_level=None, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA cache_size=-1024")  # 1 MB: the lists read the newest rows, mostly from the OS cache
            self._local.reader = conn
            with self._readers_lock:  # not self._lock: that one is held for the whole of a write
                self._readers.append(conn)
        return conn

    def _tx(self):
        db = self

        class _Tx:
            def __enter__(self_inner):
                db._lock.acquire()
                try:
                    db._conn.execute("BEGIN IMMEDIATE")
                except BaseException:
                    # e.g. "database is locked" or a closed database at shutdown: __exit__ will not
                    # run, so release here or every later write (on any thread) waits forever.
                    db._lock.release()
                    raise
                return db._conn

            def __exit__(self_inner, exc_type, exc, tb):
                try:
                    db._conn.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    db._lock.release()
                return False

        return _Tx()

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        reader = None
        try:
            reader = self._reader()
        except sqlite3.Error:
            reader = None
        if reader is not None:
            return list(reader.execute(sql, tuple(params)))
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)))

    # ------------------------------------------------------------------ writes
    def store_message(
        self,
        msg: LabMessage,
        destinations_for: Callable[[Report], list[str]] | None = None,
        direction: str = "in",
    ) -> tuple[int, list[tuple[int, Report]]]:
        stored: list[tuple[int, Report]] = []
        received = _iso(msg.received_at)
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO messages (device_id, direction, protocol, message_type, control_id, sender, peer,"
                " received_at, raw, report_count, warnings, meta) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (msg.device_id, direction, msg.protocol, msg.message_type, msg.control_id, msg.sender, msg.peer,
                 received, msg.raw, len(msg.reports), json.dumps(msg.warnings) if msg.warnings else None,
                 json.dumps(msg.meta, default=str) if msg.meta else None),
            )
            message_id = int(cur.lastrowid)
            for report in msg.reports:
                rdata = asdict(report)
                rdata.pop("attachments", None)
                cur = c.execute(
                    "INSERT INTO reports (uuid, message_id, device_id, received_at, specimen_id, patient_id,"
                    " patient_name, is_qc, observation_count, abnormal_count, report_json)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (report.id, message_id, msg.device_id, received, report.specimen.id, report.patient.id,
                     report.patient.name.full, int(report.is_qc), len(report.observations), report.abnormal_count,
                     json.dumps(rdata, default=str)),
                )
                rid = int(cur.lastrowid)
                c.executemany(
                    "INSERT INTO observations (report_id, seq, code, name, value, value_num, units,"
                    " reference_range, flags, status, observed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [(rid, o.sequence, o.code, o.name, o.value, o.numeric_value, o.units, o.reference_range,
                      ",".join(o.flags), o.status, o.observed_at) for o in report.observations],
                )
                if report.attachments:
                    c.executemany(
                        "INSERT INTO attachments (report_id, name, mime, data) VALUES (?,?,?,?)",
                        [(rid, a.name, a.mime, a.data) for a in report.attachments],
                    )
                if destinations_for is not None:
                    now = _now()
                    c.executemany(
                        "INSERT OR IGNORE INTO outbox (report_id, destination_id, status, next_attempt_at, created_at)"
                        " VALUES (?,?,'pending',?,?)",
                        [(rid, d, now, now) for d in destinations_for(report)],
                    )
                stored.append((rid, report))
        return message_id, stored

    def enqueue(self, report_ids: Iterable[int], destination_id: str) -> int:
        now = _now()
        with self._tx() as c:
            cur = c.executemany(
                "INSERT INTO outbox (report_id, destination_id, status, next_attempt_at, created_at)"
                " VALUES (?,?,'pending',?,?) ON CONFLICT(report_id, destination_id) DO UPDATE SET"
                " status='pending', next_attempt_at=excluded.next_attempt_at, last_error=NULL",
                [(rid, destination_id, now, now) for rid in report_ids],
            )
            return cur.rowcount

    # A result corrected while an earlier revision was on the wire stays queued: the correction must still go.
    _NEWER = "(SELECT r.revision FROM reports r WHERE r.id=outbox.report_id) > ?"

    def mark_sent(self, outbox_id: int, response_code: int | None = None, note: str | None = None,
                  revision: int | None = None) -> None:
        """``revision`` is the revision of the result that was delivered (None: the current one)."""
        now = _now()
        with self._tx() as c:
            if revision is None:
                c.execute(
                    "UPDATE outbox SET status='sent', attempts=attempts+1, last_attempt_at=?, sent_at=?,"
                    " response_code=?, last_error=?,"
                    " sent_revision=(SELECT r.revision FROM reports r WHERE r.id=outbox.report_id) WHERE id=?",
                    (now, now, response_code, note, outbox_id),
                )
            else:
                c.execute(
                    f"UPDATE outbox SET status=CASE WHEN {self._NEWER} THEN 'pending' ELSE 'sent' END,"
                    " attempts=attempts+1, last_attempt_at=?, sent_at=?, response_code=?, last_error=?, sent_revision=?"
                    " WHERE id=?",
                    (revision, now, now, response_code, note, revision, outbox_id),
                )

    def mark_retry(self, outbox_id: int, error: str, delay_seconds: float, response_code: int | None = None) -> None:
        now = datetime.now(UTC)
        with self._tx() as c:
            c.execute(
                "UPDATE outbox SET status='pending', attempts=attempts+1, last_attempt_at=?, last_error=?,"
                " response_code=?, next_attempt_at=? WHERE id=?",
                (_iso(now), error[:2000], response_code, _iso(now + timedelta(seconds=delay_seconds)), outbox_id),
            )

    def mark_failed(self, outbox_id: int, error: str, response_code: int | None = None,
                    revision: int | None = None) -> None:
        with self._tx() as c:
            c.execute(
                f"UPDATE outbox SET status=CASE WHEN {self._NEWER} THEN 'pending' ELSE 'failed' END,"
                " attempts=attempts+1, last_attempt_at=?, last_error=?, response_code=? WHERE id=?",
                (revision if revision is not None else 1 << 62, _now(), error[:2000], response_code, outbox_id),
            )

    def retry_failed(self, destination_id: str | None = None, outbox_ids: Iterable[int] | None = None) -> int:
        now = _now()
        sql = "UPDATE outbox SET status='pending', next_attempt_at=? WHERE status='failed'"
        params: list[Any] = [now]
        if destination_id:
            sql += " AND destination_id=?"
            params.append(destination_id)
        ids = list(outbox_ids or [])
        if ids:
            sql += f" AND id IN ({','.join('?' * len(ids))})"
            params.extend(ids)
        with self._tx() as c:
            return c.execute(sql, params).rowcount

    def correct_report(
        self,
        report_db_id: int,
        *,
        reason: str,
        corrected_by: str,
        specimen_id: str | None = None,
        patient: dict[str, str] | None = None,
        observations: dict[int, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Correct a stored result: the patient or specimen it belongs to, or a value, as entered wrongly
        on the instrument.

        ``patient`` may hold any of ``PATIENT_FIELDS`` (``family``/``given`` are the name), and
        ``observations`` maps a result's position in the report to new ``value``/``units``/``flags``
        (flags as a list or a space/comma separated string). ``None`` means "leave as it is".

        In one transaction: the result is rewritten, its revision goes up by one, the old values and
        who/when/why go into ``report_corrections``, and every delivery of it goes back in the queue, so
        destinations that already have it receive the correction (under a new idempotency key, see
        ``Report.delivery_key``) and ones that failed get another try with the corrected data. The raw
        message from the instrument is never changed.

        Returns ``{"revision", "changes", "resent_to", "queued"}``: ``resent_to`` are destinations that had
        already received an earlier revision, ``queued`` every destination now waiting to send it."""
        reason = (reason or "").strip()
        corrected_by = (corrected_by or "").strip()
        if not reason:
            raise CorrectionError("give the reason for the correction")
        if not corrected_by:
            raise CorrectionError("say who is making the correction")
        with self._tx() as c:
            row = c.execute("SELECT report_json, revision FROM reports WHERE id=?", (report_db_id,)).fetchone()
            if row is None:
                raise CorrectionError("this result is no longer stored (removed by the retention setting?)")
            data = json.loads(row["report_json"])
            report = report_from_json(data)
            previous = {"specimen_id": report.specimen.id, "patient_id": report.patient.id,
                        "patient_name": report.patient.name.full, "delivery_key": report.delivery_key}
            changes: list[dict[str, Any]] = []

            def change(what: str, old: Any, new: Any) -> bool:
                if old == new:
                    return False
                changes.append({"field": what, "old": old, "new": new})
                return True

            if specimen_id is not None:
                new_id = specimen_id.strip()
                if not new_id and report.specimen.id:
                    raise CorrectionError("the specimen ID cannot be emptied (receivers match results by it)")
                if change("Specimen ID", report.specimen.id, new_id):
                    report.specimen.id = new_id
            for key, value in (patient or {}).items():
                if key not in PATIENT_FIELDS or value is None:
                    continue
                value = str(value).strip()
                if key == "sex":
                    value = value.upper()[:1]
                    if value not in ("", "M", "F", "O", "U"):
                        raise CorrectionError("sex must be M, F, O or U (or empty)")
                if key == "birth_date" and value:
                    try:
                        datetime.strptime(value, "%Y-%m-%d")
                    except ValueError:
                        raise CorrectionError("birth date must be YYYY-MM-DD (or empty)") from None
                target, attr = ((report.patient.name, key) if key in ("family", "given") else (report.patient, key))
                label = {"id": "Patient ID", "family": "Family name", "given": "Given name",
                         "birth_date": "Birth date", "sex": "Sex"}[key]
                if change(label, getattr(target, attr), value):
                    setattr(target, attr, value)
            for index, edits in (observations or {}).items():
                if not 0 <= int(index) < len(report.observations):
                    raise CorrectionError(f"there is no result #{index + 1} in this report")
                obs = report.observations[int(index)]
                touched = False
                for key, value in edits.items():
                    if key not in OBSERVATION_FIELDS or value is None:
                        continue
                    if key == "flags":
                        new = [f for f in str(value).replace(",", " ").split()] if isinstance(value, str) \
                            else [str(f) for f in value]
                    else:
                        new = str(value).strip()
                    if key == "value" and not new:
                        raise CorrectionError(f"{obs.code}: a result value cannot be emptied")
                    old = list(obs.flags) if key == "flags" else getattr(obs, key)
                    if change(f"{obs.code} {key}", " ".join(old) if key == "flags" else old,
                              " ".join(new) if key == "flags" else new):
                        setattr(obs, key, new)
                        touched = True
                if touched:
                    obs.status = "C"  # HL7/ASTM "corrected"; FHIR status "corrected"
            if not changes:
                raise CorrectionError("nothing was changed")

            now = _now()
            revision = int(row["revision"] or 0) + 1
            report.revision = revision
            report.correction = {
                "revision": revision, "corrected_at": now, "corrected_by": corrected_by, "reason": reason,
                "previous": previous, "changes": changes,
            }
            rdata = asdict(report)
            rdata.pop("attachments", None)
            c.execute(
                "UPDATE reports SET specimen_id=?, patient_id=?, patient_name=?, abnormal_count=?, report_json=?,"
                " revision=?, corrected_at=? WHERE id=?",
                (report.specimen.id, report.patient.id, report.patient.name.full, report.abnormal_count,
                 json.dumps(rdata, default=str), revision, now, report_db_id),
            )
            c.execute("DELETE FROM observations WHERE report_id=?", (report_db_id,))
            c.executemany(
                "INSERT INTO observations (report_id, seq, code, name, value, value_num, units,"
                " reference_range, flags, status, observed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(report_db_id, o.sequence, o.code, o.name, o.value, o.numeric_value, o.units, o.reference_range,
                  ",".join(o.flags), o.status, o.observed_at) for o in report.observations],
            )
            outbox = c.execute("SELECT destination_id, status FROM outbox WHERE report_id=?", (report_db_id,)).fetchall()
            resent_to = sorted(o["destination_id"] for o in outbox if o["status"] == "sent")
            c.execute(
                "UPDATE outbox SET status='pending', attempts=0, next_attempt_at=?, last_error=NULL WHERE report_id=?",
                (now, report_db_id),
            )
            c.execute(
                "INSERT INTO report_corrections (report_id, revision, corrected_at, corrected_by, reason, changes,"
                " previous_json, resent_to) VALUES (?,?,?,?,?,?,?,?)",
                (report_db_id, revision, now, corrected_by, reason, json.dumps(changes, default=str),
                 json.dumps(data, default=str), ",".join(resent_to) or None),
            )
        return {"revision": revision, "changes": changes, "resent_to": resent_to,
                "queued": sorted(o["destination_id"] for o in outbox)}

    def reset_inflight(self) -> None:
        """Called at start-up: anything left 'sending' by a crash goes back to pending."""
        with self._tx() as c:
            c.execute("UPDATE outbox SET status='pending' WHERE status='sending'")

    def purge(self, older_than_days: int) -> int:
        if older_than_days <= 0:
            return 0
        cutoff = _iso(datetime.now(UTC) - timedelta(days=older_than_days))
        with self._tx() as c:
            # Keep anything still waiting to be delivered.
            c.execute(
                "DELETE FROM reports WHERE received_at < ? AND id NOT IN"
                " (SELECT report_id FROM outbox WHERE status IN ('pending','sending','failed'))",
                (cutoff,),
            )
            cur = c.execute(
                "DELETE FROM messages WHERE received_at < ? AND id NOT IN (SELECT message_id FROM reports"
                " WHERE message_id IS NOT NULL)", (cutoff,))
            return cur.rowcount

    # A result is synced when it was routed somewhere and every one of its deliveries went through
    # (a correction puts them back to pending, so a corrected result counts again only once resent).
    _SYNCED = ("EXISTS (SELECT 1 FROM outbox o WHERE o.report_id=r.id)"
               " AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.report_id=r.id AND o.status!='sent')")

    def synced_count(self) -> int:
        """How many results 'Clear synced' would delete."""
        return self.query(f"SELECT COUNT(*) AS n FROM reports r WHERE {self._SYNCED}")[0]["n"]

    def clear_synced(self) -> int:
        """Delete every result that has been delivered to all its destinations, with its values,
        attachments, delivery rows, correction history and (when no other result uses it) the raw
        message. Results waiting, retrying, failed or never routed are not touched."""
        with self._tx() as c:
            rows = c.execute(f"SELECT r.id, r.message_id FROM reports r WHERE {self._SYNCED}").fetchall()
            if not rows:
                return 0
            ids = [r["id"] for r in rows]
            message_ids = sorted({r["message_id"] for r in rows if r["message_id"] is not None})
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                c.execute(f"DELETE FROM reports WHERE id IN ({','.join('?' * len(chunk))})", chunk)
            for i in range(0, len(message_ids), 500):
                chunk = message_ids[i:i + 500]
                c.execute(f"DELETE FROM messages WHERE id IN ({','.join('?' * len(chunk))})"
                          " AND NOT EXISTS (SELECT 1 FROM reports r WHERE r.message_id=messages.id)", chunk)
            return len(ids)

    # ------------------------------------------------------------------ reads
    def due_outbox(self, destination_id: str, limit: int = 50) -> list[sqlite3.Row]:
        return self.query(
            "SELECT o.id AS outbox_id, o.attempts, o.sent_revision, r.id AS report_db_id, r.uuid, r.device_id,"
            " r.received_at, r.revision, r.report_json FROM outbox o JOIN reports r ON r.id=o.report_id"
            " WHERE o.destination_id=? AND o.status='pending' AND o.next_attempt_at<=?"
            " ORDER BY o.next_attempt_at, o.id LIMIT ?",
            (destination_id, _now(), limit),
        )

    def next_due(self, destination_id: str) -> datetime | None:
        rows = self.query(
            "SELECT MIN(next_attempt_at) AS t FROM outbox WHERE destination_id=? AND status='pending'",
            (destination_id,),
        )
        t = rows[0]["t"] if rows else None
        return datetime.fromisoformat(t) if t else None

    def load_report(self, report_db_id: int, with_attachments: bool = False) -> Report | None:
        rows = self.query("SELECT report_json FROM reports WHERE id=?", (report_db_id,))
        if not rows:
            return None
        report = report_from_json(json.loads(rows[0]["report_json"]))
        if with_attachments:
            for a in self.query("SELECT name, mime, data FROM attachments WHERE report_id=?", (report_db_id,)):
                report.attachments.append(Attachment(name=a["name"], mime=a["mime"], data=a["data"]))
        return report

    def outbox_stats(self) -> dict[str, dict[str, int]]:
        stats: dict[str, dict[str, int]] = {}
        for row in self.query("SELECT destination_id, status, COUNT(*) AS n FROM outbox GROUP BY destination_id, status"):
            stats.setdefault(row["destination_id"], {})[row["status"]] = row["n"]
        return stats

    def failed_items(self, destination_id: str | None = None, limit: int = 200) -> list[sqlite3.Row]:
        sql = ("SELECT o.id, o.report_id, o.destination_id, o.attempts, o.last_error, o.last_attempt_at, o.response_code,"
               " r.specimen_id, r.patient_id, r.device_id, r.received_at FROM outbox o JOIN reports r ON r.id=o.report_id"
               " WHERE o.status='failed'")
        params: list[Any] = []
        if destination_id:
            sql += " AND o.destination_id=?"
            params.append(destination_id)
        sql += " ORDER BY o.last_attempt_at DESC LIMIT ?"
        params.append(limit)
        return self.query(sql, params)

    def recent_reports(self, limit: int = 500, search: str = "", device_id: str = "",
                       since: str | None = None, include_qc: bool = True) -> list[sqlite3.Row]:
        sql = ("SELECT r.id, r.uuid, r.device_id, r.received_at, r.specimen_id, r.patient_id, r.patient_name,"
               " r.is_qc, r.observation_count, r.abnormal_count, r.revision, r.corrected_at,"
               " (SELECT GROUP_CONCAT(o.status) FROM outbox o WHERE o.report_id=r.id) AS delivery,"
               # the latest error of a delivery that hasn't gone through (failed, or waiting to retry)
               " (SELECT o.last_error FROM outbox o WHERE o.report_id=r.id AND o.status!='sent'"
               "  AND o.last_error IS NOT NULL AND o.last_error!='' ORDER BY o.last_attempt_at DESC LIMIT 1)"
               " AS delivery_error"
               " FROM reports r WHERE 1=1")
        params: list[Any] = []
        if search:
            # A corrected result is found by its old specimen/patient too
            sql += (" AND (r.specimen_id LIKE ? OR r.patient_id LIKE ? OR r.patient_name LIKE ?"
                    " OR (r.revision>0 AND r.id IN (SELECT report_id FROM report_corrections WHERE changes LIKE ?)))")
            like = f"%{search}%"
            params += [like, like, like, like]
        if device_id:
            sql += " AND r.device_id=?"
            params.append(device_id)
        if since:
            sql += " AND r.received_at>=?"
            params.append(since)
        if not include_qc:
            sql += " AND r.is_qc=0"
        sql += " ORDER BY r.received_at DESC, r.id DESC LIMIT ?"
        params.append(limit)
        return self.query(sql, params)

    def failed_outbox_ids(self, report_ids: Iterable[int]) -> list[int]:
        """Failed deliveries of these results (any destination), for 'Retry failed delivery'."""
        ids = list(report_ids)
        if not ids:
            return []
        rows = self.query(f"SELECT id FROM outbox WHERE status='failed' AND report_id IN ({','.join('?' * len(ids))})",
                          ids)
        return [int(r["id"]) for r in rows]

    def report_delivery(self, report_db_id: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT id, destination_id, status, attempts, last_error, sent_at, response_code, sent_revision FROM outbox"
            " WHERE report_id=?", (report_db_id,))

    def report_corrections(self, report_db_id: int) -> list[sqlite3.Row]:
        """The audit trail of one result, oldest first."""
        return self.query(
            "SELECT revision, corrected_at, corrected_by, reason, changes, previous_json, resent_to"
            " FROM report_corrections WHERE report_id=? ORDER BY revision", (report_db_id,))

    def report_message_raw(self, report_db_id: int) -> tuple[bytes, str]:
        rows = self.query(
            "SELECT m.raw, m.protocol FROM reports r JOIN messages m ON m.id=r.message_id WHERE r.id=?",
            (report_db_id,))
        return (bytes(rows[0]["raw"] or b""), rows[0]["protocol"]) if rows else (b"", "")

    def recent_messages(self, limit: int = 500, device_id: str = "") -> list[sqlite3.Row]:
        sql = ("SELECT id, device_id, direction, protocol, message_type, control_id, sender, peer, received_at,"
               " LENGTH(raw) AS size, report_count, warnings FROM messages")
        params: list[Any] = []
        if device_id:
            sql += " WHERE device_id=?"
            params.append(device_id)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        return self.query(sql, params)

    def message_raw(self, message_id: int) -> bytes:
        rows = self.query("SELECT raw FROM messages WHERE id=?", (message_id,))
        return bytes(rows[0]["raw"] or b"") if rows else b""

    def counts_today(self) -> dict[str, int]:
        start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        rows = self.query(
            "SELECT COUNT(*) AS reports, COALESCE(SUM(observation_count),0) AS results FROM reports WHERE received_at>=?",
            (_iso(start),))
        return {"reports": rows[0]["reports"], "results": rows[0]["results"]}
