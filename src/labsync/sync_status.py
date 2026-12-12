"""Whether a lab result or an imaging study got through to every destination it was meant for.

One place for the wording, so the Results and Imaging lists say the same thing. The label carries
a symbol and words, so it can be read without relying on colour; the tag picks the row colour.

    Synced         delivered to every destination                    calm (green)
    Sending        queued or on its way, nothing has gone wrong      neutral
    Retrying       the last try failed; LabSync will try again       needs attention (amber)
    Waiting        an image is held until its order exists           needs attention (amber)
    Failed         gave up; someone must retry or fix it             failed (red)
    Not sent       no destination takes it (for example QC)          muted
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

SYNCED = "synced"
SENDING = "sending"
RETRYING = "retrying"
HELD = "held"
FAILED = "failed"
NOT_ROUTED = "not_routed"

# Row colour tag for each state (configured in the window's theme).
# Shown as the problem of a result or study that no destination takes.
NOT_ROUTED_REASON = "No destination is set up to receive this"

TAGS = {SYNCED: "synced", SENDING: "sending", RETRYING: "attention", HELD: "attention", FAILED: "failed",
        NOT_ROUTED: "unrouted"}

# For the "Show" filter: states that are not (yet) synced, and those someone should look at.
NOT_SYNCED = (SENDING, RETRYING, HELD, FAILED, NOT_ROUTED)
NEEDS_ATTENTION = (RETRYING, HELD, FAILED)


@dataclass(frozen=True)
class SyncState:
    state: str
    label: str

    @property
    def tag(self) -> str:
        return TAGS[self.state]

    @property
    def synced(self) -> bool:
        return self.state == SYNCED


def _of(total: int, done: int) -> str:
    return f" ({done} of {total})" if total > 1 and done else ""


def lab_state(statuses: Iterable[str], has_error: bool = False, corrected: bool = False) -> SyncState:
    """``statuses``: the outbox status of the result for each destination (pending/sending/sent/failed).
    ``has_error``: a delivery that hasn't gone through has a last error (it is being retried)."""
    statuses = [s for s in statuses if s]
    if not statuses:
        return SyncState(NOT_ROUTED, "– Not sent")
    total, sent = len(statuses), statuses.count("sent")
    if sent == total:
        return SyncState(SYNCED, "✓ Synced" + (" (correction)" if corrected else ""))
    if "failed" in statuses:
        return SyncState(FAILED, "✕ Failed" + _of(total, sent))
    if has_error:
        return SyncState(RETRYING, "⚠ Retrying" + _of(total, sent))
    return SyncState(SENDING, ("… Resending correction" if corrected else "… Sending") + _of(total, sent))


def imaging_state(counts: Mapping[str, int], has_error: bool = False) -> SyncState:
    """``counts``: number of image deliveries in each state (pending/sending/held/failed/done), summed
    over the study's images and destinations."""
    counts = {k: v for k, v in counts.items() if v}
    total = sum(counts.values())
    if not total:
        return SyncState(NOT_ROUTED, "– Not sent")
    done = counts.get("done", 0)
    if done == total:
        return SyncState(SYNCED, "✓ Synced")
    if counts.get("failed"):
        return SyncState(FAILED, f"✕ Failed ({counts['failed']} image{'s' if counts['failed'] != 1 else ''})")
    if counts.get("held"):
        return SyncState(HELD, "⚠ Waiting for order")
    if has_error:
        return SyncState(RETRYING, "⚠ Retrying" + _of(total, done))
    return SyncState(SENDING, "… Sending" + _of(total, done))
