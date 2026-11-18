"""REQ-481: a run's evidence for a reader when the run is no longer in this process's memory.

Plan: revision 5, section 2 items 4, 6 and 8. After a deploy, a restart or a
Spot replacement the record a run made lives in the evidence store (backend/evidence_store.py), and the routes in
backend/routes/evidence.py ask here once they do not find the run in memory. The answers are never mixed:

- "stored"       the record was read and rebuilt (backend/evidence_codec.py), with every picture it names, or
                 with the ones that could not be had named in `missing`. `final` says whether it is the run's
                 final record, `incomplete` carries the cause when a save of the run had failed before
                 this record was written (the worker's mark, backend/evidence_persist.py rule 1), and `sealed`
                 says whether the store holds the run's seal (rule 8): only a sealed run's evidence is complete.
- "not-saved"    the store says there is no record, and the database's row for the run carries the mark
                 "durable-v1": the run's evidence was meant to be kept and is not there.
- "before"       the store has no record and the row carries no mark: a run from before TestRobin kept evidence
                 (clause 9).
- "unknown"      no record and no row, an id that is no run's, or a process that keeps nothing (no bucket named).
- "unavailable"  the store or the database could not be asked, or what is stored cannot be read. Nobody knows;
                 it is never answered as one of the others.

A picture that is absent is named in `missing`; a picture that could not be asked for makes the whole answer
unavailable, since a later try may have it. A final record is kept in memory for the next request (a report, then
its pictures), at most KEEP of them; a record that is not final is read again each time.

report() gives the run's report as it is stored, or makes it once and publishes it create-only, so everyone gets
the same bytes (clause 2), and only what is stored is ever given out (plan item 4):

- from the stored final record, when it is report-ready and every picture it names is there;
- with the note that the evidence is incomplete (clause 7), only on an established failure: a picture the
  final record names is gone; the record carries the worker's mark that a save had failed (also when later saves
  succeeded); or the run is still in this process's memory, its saves have all ended, and the store holds no
  seal or no final record: this process was the writer, so what was not saved by then will not be;
- not yet ("pending") from a final record that has no seal and no such failure when the run is not in this
  process's memory: its writer may still be at work in another process, and a report published now would say for
  good that a save failed when none did. It waits until the seal is there or the
  end of the run's owner is known (plan item 7, a later change). Complete is never said without the seal, and
  never from this process's memory, so a restart cannot turn an incomplete report into a complete one;
- not at all from a stored record that is not final and whose run is not in memory: its run was cut off, and what
  that means is decided elsewhere (plan item 7).
"""
import logging
import threading
from collections import OrderedDict

from backend import evidence_codec, evidence_persist, evidence_store

logger = logging.getLogger("testrobin")
KEEP = 2                      # final records kept rebuilt, each with its pictures
_kept = OrderedDict()
_lock = threading.Lock()      # guards _kept; never held while the store or the database is asked


class Found:
    """One answer: state, and for "stored" the record, what is missing and whether it is final; for "pdf" the
    bytes in `data`; for "unavailable" the cause."""

    def __init__(self, state, record=None, missing=(), final=False, data=None, cause=None, incomplete=None,
                 sealed=False):
        self.state, self.record, self.missing, self.final = state, record, list(missing), final
        self.data, self.cause, self.incomplete, self.sealed = data, cause, incomplete, sealed

    def __repr__(self):
        return f"Found({self.state!r}{', ' + str(self.cause) if self.cause else ''})"


class _NotAsked(Exception):
    """A picture could not be asked for."""


def _unavailable(run_id, cause):
    logger.error("REQ-481 the evidence of run %s could not be read: %s", run_id, cause)
    return Found("unavailable", cause=cause)


def mark_of(run_id):
    """What the database's row for the run says: its mark ("durable-v1"), "" for a row without one, None when
    there is no row or no database. Raises when the database cannot be asked."""
    from backend.db import get_db, use_db
    if not use_db():
        return None
    from backend.db.models import Run
    db = next(get_db())
    try:
        row = db.query(Run.evidence).filter(Run.id == run_id).first()
    finally:
        db.close()
    return None if row is None else (row[0] or "")


def find(run_id):
    """The stored evidence of a run that is not in memory, as one of the answers in the header."""
    store = evidence_persist.shared().store
    if store is None:
        return Found("unknown")
    try:
        evidence_store.EvidenceStore.prefix(run_id)
    except (ValueError, AttributeError, TypeError):
        return Found("unknown")          # not a run's id: nothing can be stored under it
    with _lock:
        if run_id in _kept:
            _kept.move_to_end(run_id)
            return _kept[run_id]
    try:
        read = store.read_record(run_id)
    except Exception as exc:  # noqa: BLE001 - the store's own reads do not raise; a store that does is unknown too
        return _unavailable(run_id, evidence_persist.cause_of(exc))
    if read.state == "unavailable":
        return _unavailable(run_id, read.cause)
    if read.state == "stored":
        def load(name):
            picture = store.read_image(run_id, name)
            if picture.state == "unavailable":
                raise _NotAsked(picture.cause)
            return picture.data if picture.state == "stored" else None
        try:
            record, missing = evidence_codec.from_stored(read.data, load)
        except _NotAsked as exc:
            return _unavailable(run_id, f"a picture could not be read ({exc})")
        except ValueError as exc:
            return _unavailable(run_id, f"the stored record cannot be used ({exc})")
        found = Found("stored", record, missing, final=read.data.get("final") is True,
                      incomplete=read.data.get("incomplete") or None)
        if found.final:
            try:
                seal = store.read_seal(run_id)
            except Exception as exc:  # noqa: BLE001
                return _unavailable(run_id, "the seal: " + evidence_persist.cause_of(exc))
            if seal.state == "unavailable":
                return _unavailable(run_id, f"the seal could not be read ({seal.cause})")
            found.sealed = seal.state == "stored"
        if found.final and found.sealed:      # an unsealed one is read again: its seal may still be on its way
            with _lock:
                _kept[run_id] = found
                while len(_kept) > KEEP:
                    _kept.popitem(last=False)
        return found
    try:
        mark = mark_of(run_id)
    except Exception as exc:  # noqa: BLE001 - a database that cannot be asked decides nothing
        return _unavailable(run_id, "the database: " + evidence_persist.cause_of(exc))
    if mark is None:
        return Found("unknown")
    return Found("not-saved" if mark == evidence_store.MARK else "before")


def report(run_id, render, live=None):
    """The run's report: "pdf" with the stored bytes; "pending" when there is nothing yet to make it from;
    "saving" when it was made and could not be stored (only then: a store that cannot be read is "unavailable",
    for a run in memory as for any other); or one of find()'s answers. `live` is the run's own
    record when the run is in memory, report-ready, and every save of it has ended. `render(record, incomplete)`
    makes the PDF; what it raises is the caller's."""
    store = evidence_persist.shared().store
    if store is None:
        return Found("unknown")
    try:
        evidence_store.EvidenceStore.prefix(run_id)
        stored = store.read_report(run_id)
    except (ValueError, AttributeError, TypeError):
        return Found("unknown")
    except Exception as exc:  # noqa: BLE001
        return _unavailable(run_id, evidence_persist.cause_of(exc))
    if stored.state == "stored":
        return Found("pdf", data=stored.data)
    if stored.state == "unavailable":
        return _unavailable(run_id, stored.cause)
    found = find(run_id)
    if found.state == "unavailable":
        return found
    whole = found.state == "stored" and found.final and found.record.report_ready()
    if whole:
        failed = bool(found.missing or found.incomplete)       # established in the store itself
        if not failed and not found.sealed and live is None:
            return Found("pending")                              # no seal yet, and its writer may still be at work
        record, incomplete = found.record, failed or not found.sealed
    elif live is not None:
        record, incomplete = live, True       # the store lacks something of it, and nothing more will be saved
    else:
        return Found("pending") if found.state == "stored" else found
    pdf = render(record, incomplete)
    try:
        return Found("pdf", data=store.publish_report(run_id, pdf))
    except evidence_store.Unavailable as exc:
        logger.error("REQ-481 the report of run %s could not be stored: %s", run_id, evidence_persist.cause_of(exc))
        return Found("saving")
