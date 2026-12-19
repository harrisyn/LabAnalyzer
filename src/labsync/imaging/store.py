"""The on-disk queue: every received instance and its delivery to each
destination. SQLite in WAL mode; each thread gets its own connection.

instances    one row per received SOP instance (the file is in images/)
deliveries   one row per (instance, destination): pending / sending / done /
             held / failed, with attempts, next attempt and the last error

A modality re-sending the same SOP instance (for example after fixing the
accession number) supersedes the earlier copy: the new file replaces it and
deliveries that were not done start again.
"""

import os
import sqlite3
import threading
import time
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS instances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sop_instance_uid TEXT NOT NULL,
    sop_class_uid TEXT,
    study_instance_uid TEXT,
    series_instance_uid TEXT,
    accession_number TEXT,
    patient_id TEXT,
    patient_name TEXT,
    study_description TEXT,
    modality TEXT,
    calling_ae TEXT,
    peer_ip TEXT,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    received_at REAL NOT NULL,
    superseded INTEGER NOT NULL DEFAULT 0,
    file_deleted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_instances_sop ON instances (sop_instance_uid) WHERE superseded = 0;
CREATE INDEX IF NOT EXISTS ix_instances_study ON instances (study_instance_uid);
CREATE INDEX IF NOT EXISTS ix_instances_received ON instances (received_at);

CREATE TABLE IF NOT EXISTS deliveries (
    instance_id INTEGER NOT NULL REFERENCES instances(id),
    destination TEXT NOT NULL,
    state TEXT NOT NULL,           -- pending | sending | done | held | failed
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    first_held_at REAL,
    last_error TEXT,
    last_outcome TEXT,
    updated_at REAL NOT NULL,
    done_at REAL,
    PRIMARY KEY (instance_id, destination)
);
CREATE INDEX IF NOT EXISTS ix_deliveries_due ON deliveries (destination, state, next_attempt_at);
-- the status counters read every few seconds: only rows still in flight / files still on disk
CREATE INDEX IF NOT EXISTS ix_deliveries_open ON deliveries (destination, state) WHERE state != 'done';
CREATE INDEX IF NOT EXISTS ix_instances_on_disk ON instances (file_deleted, size) WHERE file_deleted = 0;

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);
"""

OPEN_STATES = ("pending", "sending", "held")

# Decoded from the DICOM header, added after the first release. Added in place when missing, so an
# older queue opens without losing anything (ALTER TABLE ... ADD COLUMN is instant in SQLite).
DETAIL_COLUMNS = ("study_date", "patient_birth_date", "patient_sex", "referring_physician", "body_part",
                  "institution", "station_name")

# A study is synced when every image went to every destination it was queued for: no image without
# a delivery (never routed) and no delivery that isn't done. Superseded copies count as done.
_STUDY_SYNCED = """
    SUM(CASE WHEN EXISTS (SELECT 1 FROM deliveries d WHERE d.instance_id = i.id AND d.state != 'done')
             THEN 1 ELSE 0 END) = 0
    AND SUM(CASE WHEN i.superseded = 0 AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.instance_id = i.id)
             THEN 1 ELSE 0 END) = 0
"""


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()
        self._write_lock = threading.Lock()
        with self.connect() as db:
            db.executescript(SCHEMA)
            have = {r["name"] for r in db.execute("PRAGMA table_info(instances)")}
            for column in DETAIL_COLUMNS:
                if column not in have:
                    try:
                        db.execute(f"ALTER TABLE instances ADD COLUMN {column} TEXT")
                    except sqlite3.OperationalError as exc:  # another process added it a moment ago
                        if "duplicate column" not in str(exc).lower():
                            raise
            # A crash mid-send leaves rows in "sending": they are due again.
            db.execute("UPDATE deliveries SET state = 'pending' WHERE state = 'sending'")

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")  # a stored image must survive power loss
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    @contextmanager
    def connect(self):
        conn = self._conn()
        yield conn

    @contextmanager
    def transaction(self):
        conn = self._conn()
        with self._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    # ── receiving ─────────────────────────────────────────────────────────

    def add_instance(self, meta: dict, destinations: Iterable[str]) -> tuple[int, str | None]:
        """Record a received instance. Returns (id, path of a superseded file to delete)."""
        now = time.time()
        old_path = None
        with self.transaction() as db:
            old = db.execute(
                "SELECT id, path FROM instances WHERE sop_instance_uid = ? AND superseded = 0",
                (meta["sop_instance_uid"],),
            ).fetchone()
            if old is not None:
                db.execute("UPDATE instances SET superseded = 1 WHERE id = ?", (old["id"],))
                db.execute(
                    "UPDATE deliveries SET state = 'done', last_outcome = 'superseded', updated_at = ? "
                    "WHERE instance_id = ? AND state != 'done'",
                    (now, old["id"]),
                )
                if old["path"] != meta["path"]:
                    old_path = old["path"]
            cur = db.execute(
                """INSERT INTO instances (sop_instance_uid, sop_class_uid, study_instance_uid, series_instance_uid,
                       accession_number, patient_id, patient_name, study_description, modality, calling_ae,
                       peer_ip, path, size, received_at, study_date, patient_birth_date, patient_sex,
                       referring_physician, body_part, institution, station_name)
                   VALUES (:sop_instance_uid, :sop_class_uid, :study_instance_uid, :series_instance_uid,
                       :accession_number, :patient_id, :patient_name, :study_description, :modality,
                       :calling_ae, :peer_ip, :path, :size, :received_at, :study_date, :patient_birth_date,
                       :patient_sex, :referring_physician, :body_part, :institution, :station_name)""",
                {**{c: meta.get(c) or None for c in DETAIL_COLUMNS}, **meta,
                 "received_at": meta.get("received_at", now)},
            )
            instance_id = cur.lastrowid
            for dest in destinations:
                db.execute(
                    "INSERT INTO deliveries (instance_id, destination, state, updated_at) VALUES (?, ?, 'pending', ?)",
                    (instance_id, dest, now),
                )
        return instance_id, old_path

    def known_paths(self) -> set[str]:
        with self.connect() as db:
            return {r[0] for r in db.execute("SELECT path FROM instances WHERE file_deleted = 0")}

    # ── sending ───────────────────────────────────────────────────────────

    def claim_due(self, destination: str, limit: int, max_bytes: int) -> list[sqlite3.Row]:
        """Mark up to `limit` due deliveries (oldest first, same study first)
        as sending and return them with their instance rows."""
        now = time.time()
        with self.transaction() as db:
            rows = db.execute(
                """SELECT d.instance_id, d.attempts, d.state, d.first_held_at, i.*
                   FROM deliveries d JOIN instances i ON i.id = d.instance_id
                   WHERE d.destination = ? AND d.state IN ('pending', 'held') AND d.next_attempt_at <= ?
                   ORDER BY d.state = 'held', i.received_at, i.id
                   LIMIT ?""",
                (destination, now, limit * 4),
            ).fetchall()
            picked, total = [], 0
            study = rows[0]["study_instance_uid"] if rows else None
            for row in rows:
                if len(picked) >= limit:
                    break
                if picked and (total + row["size"] > max_bytes or row["study_instance_uid"] != study):
                    continue
                picked.append(row)
                total += row["size"]
            for row in picked:
                db.execute(
                    "UPDATE deliveries SET state = 'sending', updated_at = ? WHERE instance_id = ? AND destination = ?",
                    (now, row["instance_id"], destination),
                )
        return picked

    def mark(self, instance_id: int, destination: str, state: str, *, next_attempt_at: float = 0,
             error: str | None = None, outcome: str | None = None, count_attempt: bool = True,
             held_since: float | None = None) -> None:
        now = time.time()
        with self.transaction() as db:
            db.execute(
                """UPDATE deliveries SET state = ?, next_attempt_at = ?, last_error = ?, last_outcome = ?,
                       attempts = attempts + ?, updated_at = ?,
                       done_at = CASE WHEN ? = 'done' THEN ? ELSE done_at END,
                       first_held_at = CASE WHEN ? = 'held' THEN COALESCE(first_held_at, ?) ELSE first_held_at END
                   WHERE instance_id = ? AND destination = ?""",
                (state, next_attempt_at, (error or "")[:500] or None, outcome, 1 if count_attempt else 0, now,
                 state, now, state, held_since or now, instance_id, destination),
            )

    def release_sending(self, destination: str, next_attempt_at: float, error: str,
                        instance_ids: Iterable[int] | None = None) -> None:
        """Put claimed rows back (the destination could not be reached at all),
        without counting an attempt against each image. With ``instance_ids``
        only those rows: other sends to the same destination may be in flight."""
        sql = ("UPDATE deliveries SET state = CASE WHEN first_held_at IS NULL THEN 'pending' ELSE 'held' END, "
               "next_attempt_at = ?, last_error = ?, updated_at = ? WHERE destination = ? AND state = 'sending'")
        params: list = [next_attempt_at, error[:500], time.time(), destination]
        ids = list(instance_ids) if instance_ids is not None else None
        if ids is not None:
            if not ids:
                return
            sql += f" AND instance_id IN ({','.join('?' * len(ids))})"
            params += ids
        with self.transaction() as db:
            db.execute(sql, params)

    def retry(self, *, study_instance_uid: str | None = None, destination: str | None = None,
              states: tuple = ("held", "failed", "pending"), study_instance_uids: Iterable[str] | None = None) -> int:
        clauses, params = [f"d.state IN ({','.join('?' * len(states))})"], list(states)
        if study_instance_uid:
            clauses.append("i.study_instance_uid = ?")
            params.append(study_instance_uid)
        uids = [u for u in (study_instance_uids or []) if u]
        if uids:
            clauses.append(f"i.study_instance_uid IN ({','.join('?' * len(uids))})")
            params += uids
        if destination:
            clauses.append("d.destination = ?")
            params.append(destination)
        with self.transaction() as db:
            cur = db.execute(
                f"""UPDATE deliveries SET next_attempt_at = 0,
                        state = CASE WHEN state = 'failed' THEN 'pending' ELSE state END,
                        first_held_at = CASE WHEN state = 'failed' THEN NULL ELSE first_held_at END
                    WHERE rowid IN (SELECT d.rowid FROM deliveries d JOIN instances i ON i.id = d.instance_id
                                    WHERE {' AND '.join(clauses)} AND i.file_deleted = 0)""",
                params,
            )
            return cur.rowcount

    def discard(self, *, study_instance_uids: Iterable[str] | None = None, destination: str | None = None,
                states: tuple = ("pending", "held", "failed")) -> int:
        """Stop sending: matching deliveries become done (outcome 'discarded'). The files are then removed by
        the normal clean-up after the retention period, so a mistake can still be re-sent from the modality."""
        clauses, params = [f"d.state IN ({','.join('?' * len(states))})"], list(states)
        uids = [u for u in (study_instance_uids or []) if u]
        if uids:
            clauses.append(f"i.study_instance_uid IN ({','.join('?' * len(uids))})")
            params += uids
        if destination:
            clauses.append("d.destination = ?")
            params.append(destination)
        now = time.time()
        with self.transaction() as db:
            cur = db.execute(
                f"""UPDATE deliveries SET state = 'done', last_outcome = 'discarded', done_at = ?, updated_at = ?,
                        last_error = 'Discarded on request'
                    WHERE rowid IN (SELECT d.rowid FROM deliveries d JOIN instances i ON i.id = d.instance_id
                                    WHERE {' AND '.join(clauses)})""",
                [now, now, *params],
            )
            return cur.rowcount

    def queue_summary(self, limit: int = 30) -> list[dict]:
        """Studies with images not yet delivered (waiting, sending, held or failed), oldest first, per state:
        who and what they are, how many images, the last error and when the next try is. Only rows still in
        flight are read (ix_deliveries_open), so this stays cheap however much was sent before."""
        with self.connect() as db:
            rows = db.execute(
                """SELECT i.study_instance_uid, d.destination, d.state, COUNT(*) AS images,
                          COALESCE(SUM(i.size), 0) AS bytes, MIN(i.received_at) AS first_received,
                          MAX(i.received_at) AS last_received, MIN(d.next_attempt_at) AS next_attempt_at,
                          MIN(d.first_held_at) AS held_since, MAX(d.attempts) AS attempts,
                          MAX(d.last_error) AS last_error, MAX(i.patient_name) AS patient_name,
                          MAX(i.patient_id) AS patient_id, MAX(i.accession_number) AS accession_number,
                          MAX(i.modality) AS modality, MAX(i.study_description) AS study_description,
                          MAX(i.study_date) AS study_date, MAX(i.calling_ae) AS calling_ae
                   FROM deliveries d JOIN instances i ON i.id = d.instance_id
                   WHERE d.state != 'done'
                   GROUP BY i.study_instance_uid, d.destination, d.state
                   ORDER BY first_received
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            state = item["state"]
            if state == "held" or (state in ("pending", "sending") and item["held_since"]):
                item["state"] = "held"  # waiting for the destination to accept it (e.g. no order yet)
            elif state in ("pending", "sending"):
                item["state"] = "waiting"
            item["last_error"] = (item["last_error"] or "")[:300] or None
            out.append(item)
        return out

    # ── housekeeping ──────────────────────────────────────────────────────

    def deletable(self, older_than: float, limit: int = 500) -> list[sqlite3.Row]:
        """Files delivered everywhere (or superseded) and received before `older_than`."""
        with self.connect() as db:
            return db.execute(
                """SELECT i.id, i.path FROM instances i
                   WHERE i.file_deleted = 0 AND (i.superseded = 1 OR i.received_at < ?)
                     AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.instance_id = i.id AND d.state != 'done')
                   LIMIT ?""",
                (older_than, limit),
            ).fetchall()

    def mark_file_deleted(self, ids: list[int]) -> None:
        if not ids:
            return
        with self.transaction() as db:
            db.executemany("UPDATE instances SET file_deleted = 1 WHERE id = ?", [(i,) for i in ids])

    def log_event(self, level: str, message: str) -> None:
        with self.transaction() as db:
            db.execute("INSERT INTO events (at, level, message) VALUES (?, ?, ?)", (time.time(), level, message[:1000]))
            db.execute("DELETE FROM events WHERE id < (SELECT MAX(id) - 2000 FROM events)")

    # ── reporting ─────────────────────────────────────────────────────────

    def counts(self) -> dict:
        with self.connect() as db:
            rows = db.execute("SELECT destination, state, COUNT(*) AS n FROM deliveries "
                              "WHERE state != 'done' GROUP BY destination, state").fetchall()
            today = db.execute("SELECT COUNT(*) FROM instances WHERE received_at >= ? AND superseded = 0",
                               (time.time() - 86400,)).fetchone()[0]
            on_disk = db.execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM instances WHERE file_deleted = 0").fetchone()
        by_dest: dict = {}
        for r in rows:
            by_dest.setdefault(r["destination"], {})[r["state"]] = r["n"]
        totals = {s: sum(d.get(s, 0) for d in by_dest.values()) for s in ("pending", "sending", "held", "failed")}
        return {"by_destination": by_dest, "totals": totals, "received_24h": today,
                "files_on_disk": on_disk[0], "bytes_on_disk": on_disk[1]}

    def recent_studies(self, limit: int = 50, problems_only: bool = False, search: str = "",
                       since: float | None = None) -> list[dict]:
        """The latest studies (newest image first) with per-destination delivery counts and the
        details decoded from their headers. Studies whose images were never queued for any
        destination are included (with no destinations), so nothing received is hidden.

        ``search`` matches patient name or ID, accession number or study description; ``since``
        (epoch seconds) leaves out studies whose newest image came before it.

        Three indexed queries whatever the size of the queue: walk instances newest first (received
        index) until ``limit`` studies are seen, then aggregate just those studies. The window
        calls this every few seconds, so it must not scan or group the whole table.
        """
        with self.connect() as db:
            uids: list = []
            seen: set = set()
            where, params = ["i.superseded = 0"], []
            if since is not None:
                where.append("i.received_at >= ?")
                params.append(since)
            if search:
                where.append("(i.patient_name LIKE ? OR i.patient_id LIKE ? OR i.accession_number LIKE ?"
                             " OR i.study_description LIKE ?)")
                params += [f"%{search}%"] * 4
            if problems_only:
                cur = db.execute(
                    f"""SELECT i.study_instance_uid FROM instances i JOIN deliveries d ON d.instance_id = i.id
                        WHERE {' AND '.join(where)} AND d.state IN ('held', 'failed')
                        ORDER BY i.received_at DESC""", params)
            else:
                cur = db.execute(f"SELECT i.study_instance_uid FROM instances i WHERE {' AND '.join(where)}"
                                 " ORDER BY i.received_at DESC", params)
            for (uid,) in cur:
                if uid not in seen:
                    seen.add(uid)
                    uids.append(uid)
                    if len(uids) >= limit:
                        break
            cur.close()
            if not uids:
                return []
            named = [u for u in uids if u is not None]
            marks = ",".join("?" * len(named)) or "NULL"
            match = f"(i.study_instance_uid IN ({marks})" + (" OR i.study_instance_uid IS NULL)" if None in seen
                                                            else ")")
            details = ", ".join(f"MAX(i.{c}) AS {c}" for c in DETAIL_COLUMNS)
            studies = {
                r["study_instance_uid"]: r for r in db.execute(
                    f"""SELECT i.study_instance_uid, MAX(i.patient_name) AS patient_name,
                               MAX(i.patient_id) AS patient_id, MAX(i.accession_number) AS accession_number,
                               MAX(i.modality) AS modality, MAX(i.study_description) AS study_description,
                               MAX(i.calling_ae) AS calling_ae, MAX(i.peer_ip) AS peer_ip, {details},
                               MIN(i.received_at) AS first_received,
                               MAX(i.received_at) AS last_received, COUNT(DISTINCT i.id) AS instances,
                               GROUP_CONCAT(DISTINCT i.modality) AS modalities
                        FROM instances i
                        WHERE i.superseded = 0 AND {match}
                        GROUP BY i.study_instance_uid""", named)}
            dests_by_study: dict = {}
            for st in db.execute(
                    f"""SELECT i.study_instance_uid, d.destination, d.state, COUNT(*) AS n,
                               MAX(d.last_error) AS last_error, MAX(d.last_outcome) AS last_outcome,
                               MAX(d.done_at) AS done_at
                        FROM deliveries d JOIN instances i ON i.id = d.instance_id
                        WHERE i.superseded = 0 AND {match}
                        GROUP BY i.study_instance_uid, d.destination, d.state""", named):
                dests = dests_by_study.setdefault(st["study_instance_uid"], {})
                entry = dests.setdefault(st["destination"], {"counts": {}, "last_error": None, "done_at": None})
                entry["counts"][st["state"]] = st["n"]
                if st["state"] != "done" and st["last_error"]:
                    entry["last_error"] = st["last_error"]
                if st["state"] == "done":
                    entry["done_at"] = st["done_at"]
            return [{**dict(studies[u]), "destinations": dests_by_study.get(u, {})} for u in uids if u in studies]

    def _synced_studies(self, db) -> list[sqlite3.Row]:
        return db.execute(
            f"""SELECT i.study_instance_uid, COUNT(*) AS n FROM instances i
                GROUP BY i.study_instance_uid
                HAVING {_STUDY_SYNCED}
                   AND SUM(CASE WHEN EXISTS (SELECT 1 FROM deliveries d WHERE d.instance_id = i.id)
                                THEN 1 ELSE 0 END) > 0""").fetchall()

    def synced_counts(self) -> tuple[int, int]:
        """(studies, images) that 'Clear synced' would delete."""
        with self.connect() as db:
            rows = self._synced_studies(db)
        return len(rows), sum(r["n"] for r in rows)

    def clear_synced(self) -> tuple[int, int, list[str]]:
        """Forget every study whose images all went to every destination they were queued for.

        Studies with any image waiting, held for an order, failed or never routed are kept whole,
        so a study is never split. Returns (studies, images, paths of files still on disk to delete)."""
        with self.transaction() as db:
            studies = [r["study_instance_uid"] for r in self._synced_studies(db)]
            if not studies:
                return 0, 0, []
            rows = []
            for uid in studies:
                rows += db.execute("SELECT id, path, file_deleted FROM instances WHERE study_instance_uid IS ?",
                                   (uid,)).fetchall()
            ids = [r["id"] for r in rows]
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                db.execute(f"DELETE FROM deliveries WHERE instance_id IN ({marks})", chunk)
                db.execute(f"DELETE FROM instances WHERE id IN ({marks})", chunk)
        return len(studies), len(ids), [r["path"] for r in rows if not r["file_deleted"]]

    def events(self, limit: int = 100) -> list[dict]:
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT at, level, message FROM events ORDER BY id DESC LIMIT ?", (limit,))]


def fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return  # not supported on Windows; NTFS journals the rename
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
