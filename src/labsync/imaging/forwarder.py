"""Sends queued images to each destination until they arrive.

One worker per destination. Each round a sender takes a batch of due images
(same study, up to N files / M bytes) and sends them. HTTPS destinations
(Serenity, DICOMweb) get several senders (``parallel_sends``, default 3), so
the next batch is on its way while the server is still filing the last one;
C-STORE destinations keep a single association.

- stored  -> done
- retry   -> try again with growing waits: 30 s, 1, 2, 5, 10, then every 15 min, forever
- hold    -> the destination isn't ready for it yet (e.g. no matching order). Try again at 5, 15, 30 min, then
             hourly for hold_retry_days (default 7), then mark failed (still
             retryable from the page).
- reject  -> failed; never sent again unless retried by hand
- destination unreachable (offline, server down, bad credentials) -> nothing is counted
  against the images; the whole destination pauses 15 s, 30 s, 1, 2, 5 min...
- batch refused as too large (HTTP 413) -> nothing is counted against the images;
  batches for that destination are halved (down to one image) until restart.
"""

import logging
import threading
import time
from collections.abc import Callable

from .destinations import HOLD, REJECT, RETRY, STORED, TooLarge, Unreachable
from .store import Store

logger = logging.getLogger(__name__)

RETRY_WAITS = [30, 60, 120, 300, 600, 900]
HOLD_WAITS = [300, 900, 1800, 3600]
PAUSE_WAITS = [15, 30, 60, 120, 300]
BATCH_SETTLE_SECONDS = 1.0
DEFAULT_PARALLEL_SENDS = 3
MAX_PARALLEL_SENDS = 8


def wait_for(waits: list[int], attempt: int) -> int:
    return waits[min(attempt, len(waits) - 1)]


class DestinationWorker:
    def __init__(self, destination, store: Store, config, wake: threading.Event):
        self.destination = destination
        self.store = store
        self.config = config
        self.wake = wake
        self.stop_event = threading.Event()
        self.lock = threading.Lock()  # the counters below are shared by this destination's senders
        self.senders = self._sender_count(destination)
        self.threads = [threading.Thread(target=self._run, name=f"send-{destination.id}-{i + 1}", daemon=True)
                        for i in range(self.senders)]
        self.thread = self.threads[0]
        self.paused_until = 0.0
        self.pause_count = 0
        self.last_error = ""
        self.last_success_at = None
        self.sent_total = 0
        self.batch_limit = 0  # 0 = the configured batch size; set after a "too large" (413)

    def _sender_count(self, destination) -> int:
        if not getattr(destination, "parallel_sends", False):
            return 1
        try:
            wanted = int(self.config.get("parallel_sends") or DEFAULT_PARALLEL_SENDS)
        except (TypeError, ValueError):
            wanted = DEFAULT_PARALLEL_SENDS
        return max(1, min(MAX_PARALLEL_SENDS, wanted))

    def start(self):
        for thread in self.threads:
            thread.start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()

    def status(self) -> dict:
        now = time.time()
        return {
            "id": self.destination.id,
            "name": self.destination.name,
            "configured": self.destination.configured,
            "paused_for": max(0, int(self.paused_until - now)),
            "last_error": self.last_error,
            "last_success_at": self.last_success_at,
            "sent_since_start": self.sent_total,
            "parallel_sends": self.senders,
            "batch_limit": self.batch_limit or None,
        }

    def _run(self):
        while not self.stop_event.is_set():
            try:
                did_work = self.run_once()
            except Exception:
                logger.exception("sending to %s crashed; continuing", self.destination.id)
                did_work = False
            if not did_work and self.wake.wait(timeout=5):
                self.wake.clear()
                # Images of a study arrive a few per second: wait a
                # moment so they go together in one request.
                self.stop_event.wait(BATCH_SETTLE_SECONDS)

    def _batch_size(self) -> int:
        configured = int(self.config.get("batch_max_instances") or 10)
        return min(configured, self.batch_limit) if self.batch_limit else configured

    def run_once(self) -> bool:
        now = time.time()
        if now < self.paused_until or not self.destination.configured:
            return False
        rows = self.store.claim_due(
            self.destination.id,
            self._batch_size(),
            int(self.config.get("batch_max_bytes") or 40 * 1024 * 1024),
        )
        if not rows:
            return False
        # Files deleted by hand can never be sent
        import os

        present = [r for r in rows if os.path.exists(r["path"])]
        present_ids = {r["instance_id"] for r in present}
        for r in rows:
            if r["instance_id"] not in present_ids:
                self.store.mark(r["instance_id"], self.destination.id, "failed", error="File is missing from disk",
                                outcome=REJECT)
        if not present:
            return True
        mine = [r["instance_id"] for r in present]  # release only these: other senders may be mid-request
        try:
            outcomes = self.destination.send(present)
        except TooLarge as exc:
            with self.lock:
                smaller = max(1, len(present) // 2)
                changed = not self.batch_limit or smaller < self.batch_limit
                if changed:
                    self.batch_limit = smaller
            self.store.release_sending(self.destination.id, 0, str(exc), instance_ids=mine)
            if changed:
                count = "one image" if smaller == 1 else f"{smaller} images"
                self.store.log_event("warning", f"{self.destination.name}: {exc}. Sending {count} per request "
                                                f"from now on (until LabSync restarts).")
                logger.warning("%s: %s; batches now %s", self.destination.id, exc, smaller)
            return True
        except Unreachable as exc:
            message = str(exc)
            with self.lock:
                wait = wait_for(PAUSE_WAITS, self.pause_count)
                self.pause_count += 1
                self.paused_until = time.time() + wait
                first_time = message != self.last_error
            if first_time:
                self.store.log_event("warning", f"{self.destination.name}: {message}. Images are kept and will be sent when it's back.")
            # Rows go back to pending before the error is published, so anyone who sees the error
            # (the GUI, a status check-in) also sees the images waiting, never still "sending".
            self.store.release_sending(self.destination.id, self.paused_until, message, instance_ids=mine)
            self.last_error = message
            logger.warning("%s unreachable (%s); pausing %ss", self.destination.id, message, wait)
            return False
        except Exception as exc:
            logger.exception("sending to %s failed", self.destination.id)
            self.store.release_sending(self.destination.id, time.time() + 60, f"{exc.__class__.__name__}: {exc}",
                                       instance_ids=mine)
            self.last_error = str(exc)
            return False

        with self.lock:
            was_paused = self.pause_count
            self.pause_count = 0
            self.last_error = ""
        if was_paused:
            self.store.log_event("info", f"{self.destination.name}: connection is back")
        self._apply(present, outcomes)
        return True

    def _apply(self, rows, outcomes):
        now = time.time()
        hold_days = float(self.config.get("hold_retry_days") or 7)
        for row, result in zip(rows, outcomes, strict=False):
            dest = self.destination.id
            if result.outcome == STORED:
                self.store.mark(row["instance_id"], dest, "done", outcome=STORED)
                with self.lock:
                    self.sent_total += 1
                    self.last_success_at = now
            elif result.outcome == HOLD:
                first = row["first_held_at"] or now
                if now - first > hold_days * 86400:
                    self.store.mark(row["instance_id"], dest, "failed", error=result.detail, outcome=HOLD)
                    self.store.log_event("error", f"{self.destination.name}: gave up after {hold_days:g} days on "
                                                  f"accession {row['accession_number'] or '(none)'}: {result.detail}")
                else:
                    held_count = row["attempts"] if row["state"] == "held" else 0
                    self.store.mark(row["instance_id"], dest, "held", outcome=HOLD, error=result.detail,
                                    next_attempt_at=now + wait_for(HOLD_WAITS, held_count), held_since=first)
            elif result.outcome == REJECT:
                self.store.mark(row["instance_id"], dest, "failed", error=result.detail, outcome=REJECT)
                self.store.log_event("error", f"{self.destination.name} refused {row['sop_instance_uid']}: {result.detail}")
            else:  # retry
                self.store.mark(row["instance_id"], dest, "pending", outcome=RETRY, error=result.detail,
                                next_attempt_at=now + wait_for(RETRY_WAITS, row["attempts"]))


class Forwarder:
    def __init__(self, store: Store, config, destinations_factory: Callable[[], list]):
        self.store = store
        self.config = config
        self.factory = destinations_factory
        self.wake = threading.Event()
        self.workers: dict[str, DestinationWorker] = {}

    def start(self):
        self.reload()

    def reload(self):
        """(Re)create workers to match the configured destinations."""
        wanted = {d.id: d for d in self.factory()}
        for dest_id in list(self.workers):
            if dest_id not in wanted:
                self.workers.pop(dest_id).stop()
        for dest_id, dest in wanted.items():
            worker = self.workers.get(dest_id)
            if worker is not None:
                if worker.senders == worker._sender_count(dest):
                    worker.destination = dest
                    continue
                # The number of senders changed: the old ones finish their request and stop
                self.workers.pop(dest_id).stop()
            worker = DestinationWorker(dest, self.store, self.config, self.wake)
            self.workers[dest_id] = worker
            worker.start()
        self.nudge()

    def nudge(self):
        self.wake.set()

    def stop(self):
        for worker in self.workers.values():
            worker.stop()

    def status(self) -> list[dict]:
        return [w.status() for w in self.workers.values()]
