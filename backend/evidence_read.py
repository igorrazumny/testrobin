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
  row names an owner that backend/run_owner.py finds gone (then no seal will ever come, and the report carries
  the note). An owner that is alive or cannot be
  judged leaves it waiting. Complete is never said without the seal, and never from this process's memory, so a
  restart cannot turn an incomplete report into a complete one;
- the interrupted report, whenever the row of a run that is not in memory says the run was interrupted,
  whatever the store holds beside it: a final record, sealed or not, marked or not. The row has the first word,
  so that the report and the run page never disagree;
- from a stored record that is not final and whose run is not in memory, only once the run's row says the run
  was interrupted (backend/run_sweep.py wrote that on evidence of its owner's end): then from a settled copy of
  that record, as an execution error with the note that TestRobin stopped during the run (clause 6). The stored
  record itself is never rewritten. Until the row says so the report waits ("pending"). A row that ended as
  completed or aborted gets clause 7a's report, and one its own process wrote as failed gets the interrupted
  report too (clause 7c), each only once that process is confirmed gone.

state() gives the evidence state the page shows (clause 7b): a published report's own verdict, stored with it,
and otherwise the very decision a report would be made from (_decide), so the page and the report never disagree.

run() gives what the run page reads (the shape of backend/orchestrator.py's ExecutionRun.to_dict) for a run that
is not in memory (plan item 8). The row decides the status: "running" until its owner ends it or the sweep marks
it interrupted (backend/run_sweep.py), then what was written, with the reason as status_message. The steps come
from the stored record (final or not), or, where nothing is stored, from the run's step rows; with neither there
are none, and the page words such a run by its own rules. A run with no row is nobody's here, as before. The
run's warnings (REQ-586) are read from its final record, which carries them (clause 1a); a run with no final
record stored has none to show.
"""
import copy
import logging
import threading
from collections import OrderedDict
from datetime import timezone

from backend import evidence_codec, evidence_persist, evidence_store

logger = logging.getLogger("testrobin")
KEEP = 2                      # final records kept rebuilt, each with its pictures
_kept = OrderedDict()
_lock = threading.Lock()      # guards _kept; never held while the store or the database is asked


class Found:
    """One answer: state, and for "stored" the record, what is missing and whether it is final; for "pdf" the
    bytes in `data`; for "unavailable" the cause."""

    def __init__(self, state, record=None, missing=(), final=False, data=None, cause=None, incomplete=None,
                 sealed=False, warnings=()):
        self.state, self.record, self.missing, self.final = state, record, list(missing), final
        self.data, self.cause, self.incomplete, self.sealed = data, cause, incomplete, sealed
        self.warnings = list(warnings)         # the run's own warnings as its final record carries them (clause 1a)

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


def find(run_id, pictures=True):
    """The stored evidence of a run that is not in memory, as one of the answers in the header. With `pictures`
    false no picture is asked for (each reads as missing) and nothing is kept: for a reader that wants the steps
    only, as the run page does."""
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
            return _kept[run_id]            # whole, pictures and all: good for either reader
    try:
        read = store.read_record(run_id)
    except Exception as exc:  # noqa: BLE001 - the store's own reads do not raise; a store that does is unknown too
        return _unavailable(run_id, evidence_persist.cause_of(exc))
    if read.state == "unavailable":
        return _unavailable(run_id, read.cause)
    if read.state == "stored":
        def load(name):
            if not pictures:
                return None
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
                      incomplete=read.data.get("incomplete") or None,
                      warnings=[w for w in (read.data.get("warnings") or []) if isinstance(w, dict)])
        if found.final and pictures:              # the run page's read (no pictures) needs no seal and keeps nothing
            try:
                seal = store.read_seal(run_id)
            except Exception as exc:  # noqa: BLE001
                return _unavailable(run_id, "the seal: " + evidence_persist.cause_of(exc))
            if seal.state == "unavailable":
                return _unavailable(run_id, f"the seal could not be read ({seal.cause})")
            found.sealed = seal.state == "stored"
        if found.final and found.sealed and pictures:   # an unsealed one is read again: its seal may still be on its way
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
    makes the PDF; what it raises is the caller's. The report is published with its verdict (_decide's word and
    whether the run's final record stood behind it), which state() reads back."""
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
    instead, record, word, final = _decide(run_id, live)
    if instead is not None:
        return instead
    pdf = render(record, word != "complete")
    try:
        return Found("pdf", data=store.publish_report(run_id, pdf, {"evidence": word, "final": "1" if final else "0"}))
    except evidence_store.Unavailable as exc:
        logger.error("REQ-481 the report of run %s could not be stored: %s", run_id, evidence_persist.cause_of(exc))
        return Found("saving")


def _decide(run_id, live=None):
    """What a report of the run would be made from, now, with nothing made or published: (None, record, word,
    final), where word is "complete", "failed" (a save failed, or the final evidence was never saved) or "stopped"
    (the interrupted report) and final says whether the run's final record stands behind it; or (answer, ...) with
    the Found to give instead: one of find()'s, or "pending". report() and state() both decide here, so what the
    page says and what the report says are one decision."""
    found = find(run_id)
    if found.state == "unavailable":
        return found, None, None, False
    whole = found.state == "stored" and found.final and found.record.report_ready()
    if whole:
        failed = bool(found.missing or found.incomplete)       # established in the store itself
        record, word = found.record, "failed" if failed or not found.sealed else "complete"
        if live is None:
            # The run's row has the first word for every stored record of a run this process does not hold: a row
            # that says interrupted gives the interrupted report, whatever the store shows beside it (a mark, a
            # missing picture, even a seal that landed late), so that the report and the run page never disagree.
            # Only then: no seal and no failure, is its writer still at work?
            try:
                row = row_of(run_id)
                if _interrupted(row):
                    record, word = _cut_off(found.record, row), "stopped"
                elif not failed and not found.sealed and _writer_ended(row) is None:
                    return Found("pending"), None, None, False
            except Exception as exc:  # noqa: BLE001 - a row or an owner that cannot be asked decides nothing
                return _unavailable(run_id, "the run's row or its owner: " + evidence_persist.cause_of(exc)), None, None, False
        return None, record, word, True
    if live is not None:
        return None, live, "failed", False    # the store lacks something of it, and nothing more will be saved
    if found.state != "stored":
        return found, None, None, False
    try:
        row = row_of(run_id)
    except Exception as exc:  # noqa: BLE001 - a database that cannot be asked decides nothing
        return _unavailable(run_id, "the database: " + evidence_persist.cause_of(exc)), None, None, False
    if _interrupted(row):
        return None, _cut_off(found.record, row), "stopped", False
    try:
        record, word = _ended_unsaved(found.record, row), "failed"
        if record is None and _failed_unsaved(row):     # clause 7c: as an interrupted run's
            record, word = _cut_off(found.record, row), "stopped"
    except Exception as exc:  # noqa: BLE001 - an owner that cannot be asked about decides nothing
        return _unavailable(run_id, "the run's owner: " + evidence_persist.cause_of(exc)), None, None, False
    if record is None:
        return Found("pending"), None, None, False
    return None, record, word, False


def row_of(run_id):
    """The database's row for the run with its step rows, as a dict; None when there is no row or no database.
    Raises when the database cannot be asked."""
    from backend.db import get_db, use_db
    if not use_db():
        return None
    from backend.db.models import Organization, Run, RunStep
    from backend.demo import ORG_SLUG
    db = next(get_db())
    try:
        row = db.query(Run.status, Run.result_summary, Run.app_id, Run.created_at, Run.finished_at, Run.owner, Organization.slug).outerjoin(
            Organization, Organization.id == Run.org_id).filter(Run.id == run_id).first()
        if row is None:
            return None
        steps = db.query(RunStep.step_order, RunStep.status, RunStep.result).filter(RunStep.run_id == run_id).order_by(RunStep.step_order).all()
    finally:
        db.close()
    return {"status": row[0], "summary": row[1] if isinstance(row[1], dict) else {}, "app_id": row[2],
            "created_at": row[3], "finished_at": row[4], "owner": row[5], "demo": row[6] == ORG_SLUG,
            "steps": [tuple(s) for s in steps]}


def _epoch(moment):
    """A row's time (stored without a zone, in UTC) as the seconds the run page counts in; None stays None."""
    if moment is None:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()


_WORDS = {"passed": ("done", "passed"), "failed": ("failed", "element_not_found"),
          "skipped": ("skipped", "pending", "not_run"), "errors": ("error",)}


def run(run_id):
    """What the run page reads for a run that is not in memory: "run" with the dictionary in `data`; "unknown"
    when no row knows the run; "unavailable" when the database or the store could not be asked."""
    try:
        evidence_store.EvidenceStore.prefix(run_id)
    except (ValueError, AttributeError, TypeError):
        return Found("unknown")
    try:
        row = row_of(run_id)
    except Exception as exc:  # noqa: BLE001 - a database that cannot be asked decides nothing
        return _unavailable(run_id, "the database: " + evidence_persist.cause_of(exc))
    if row is None or row["demo"]:
        # REQ-612: a demo visitor's run is readable only while it is in memory and theirs (backend/demo.py). The demo
        # keeps bare rows of the last day to count its caps; such a row is nobody's run here, as before this change.
        # Told by the row's organization, which is durable, never by memory.
        return Found("unknown")
    found = find(run_id, pictures=False)    # the page asks the evidence routes for pictures; none is read here
    if found.state == "unavailable":
        return found
    record = found.record if found.state == "stored" else None
    if record is not None:
        results = [{"step_number": s.step_number, "status": s.actual_status, "action_sent": None,
                    "result_data": {"status": s.actual_status, "verification_method": s.verification_method,
                                    "step_summary": s.step_summary, "error": s.error},
                    "started_at": s.started_at, "finished_at": s.finished_at, "retries": 0, "error": s.error}
                   for s in record.steps]
    else:
        results = [{"step_number": order, "status": status, "action_sent": None, "result_data": result,
                    "started_at": None, "finished_at": None, "retries": 0,
                    "error": result.get("error") if isinstance(result, dict) else None}
                   for order, status, result in row["steps"]]
    kept = row["summary"]
    summary = {word: kept.get(word, sum(1 for r in results if str(r["status"]).lower() in statuses))
               for word, statuses in _WORDS.items()}
    summary["total"] = kept.get("total", len(results))
    return Found("run", data={
        "run_id": run_id, "session_id": "", "status": row["status"], "total_steps": summary["total"],
        "current_step": len(results),
        "started_at": record.created_at if record is not None else _epoch(row["created_at"]),
        "finished_at": _epoch(row["finished_at"]), "status_message": kept.get("status_message"),
        "next_check_at": None, "app_id": row["app_id"] or "", "title": record.title if record is not None else "",
        "results": results, "warnings": list(found.warnings) if record is not None else [], "headless": record is not None and record.mode == "headless",
        "summary": summary})


def _cut_off(record, row):
    """The copy the report of an interrupted run is made from: the stored record as it was, ended at the moment
    the row was marked, as an execution error. A copy of its own, always: `record` may be the rebuilt record this
    module keeps for every other reader (a sealed final one), and that one stays as the store holds it.
    """
    reason = row["summary"].get("status_message") or "TestRobin stopped during the run"
    record = copy.deepcopy(record)
    record.finalize()
    record.finished_at = _epoch(row["finished_at"]) or record.finished_at
    record.overall_status, record.interrupted = "error", reason
    record.execution_summary = f"{reason}. " + _saved_summary(record, "Overall status: error.")
    return record


def _saved_summary(record, tail):
    """The overview of a report made from the saved steps of a run that had, or may have had, more: it counts what
    was saved and says nothing of what was executed (the record's own fallback says "Executed n steps")."""
    total, passed, failed, errors, skipped = record._status_counts()
    return (f"{total} step{'s' if total != 1 else ''} saved: {passed} passed, {failed} failed, {errors} errored, "
            f"{skipped} skipped. {tail}")


def _writer_ended(row):
    """Whether the process that was saving a run's evidence is known to have ended: "interrupted" when the row
    says so (the sweep wrote it on evidence), "gone" when the row's owner is judged gone now, None otherwise:
    no row, no owner, an owner that is alive, or one nobody can judge (unknown is never gone)."""
    if row is None:
        return None
    if _interrupted(row):
        return "interrupted"
    if not row["owner"]:
        return None
    from backend import run_owner, run_sweep
    verdict, _why = run_sweep.shared().owners.verdict(row["owner"])
    return "gone" if verdict == run_owner.GONE else None


def _interrupted(row):
    """Whether the run's row says the run was interrupted (backend/run_sweep.py wrote that on evidence)."""
    return row is not None and row["summary"].get("interrupted") is True and row["status"] != "running"


ENDED = ("completed", "aborted")


def _failed_unsaved(row):
    """Clause 7c: the run's row says failed by its own process's word (not the sweep's: that is _interrupted), and
    that process is confirmed gone. Asked only where the store holds no final record."""
    return row is not None and row["status"] == "failed" and not _interrupted(row) and _writer_ended(row) == "gone"


# Clause 7b: the evidence state as the page words it. "complete" and "not_kept" show nothing.
SAID = {
    "complete": None, "not_kept": None,
    "saving": "Evidence is being saved.",
    "failed": ("Evidence incomplete: a save of this run's evidence failed. The test's result is unchanged. "
               "The report holds what was recorded; steps or pictures may be missing."),
    "stopped": "Evidence incomplete: TestRobin stopped during this run. The report holds the steps saved before it stopped.",
    "not_saved": "Evidence not saved: this run's evidence could not be stored. The test's result is unchanged, and no report is available.",
    "unknown": "This run's evidence state could not be read. Reload the page to try again.",
}
NO_WARNINGS = "Warnings raised during this run were not recorded."


def _said(word, final=True):
    """One state: its word, its sentence, and whether the run's warnings are known (only a final record has them)."""
    unrecorded = not final and word in ("failed", "stopped", "not_saved")
    return {"state": word, "text": SAID[word], "warnings_recorded": not unrecorded, "note": NO_WARNINGS if unrecorded else None}


def state(run_id, live=None):
    """Clause 7b: the state of a run's evidence. Never raises; whatever cannot be asked is "unknown", never complete
    and never incomplete. In this order:

    1. This process is still writing the run: "saving", and nothing is asked.
    2. The run's evidence is not kept, known without the store: this process decided so (a demo visitor's run,
       REQ-612), there is no store, or the database's row carries no mark or does not exist. Then nothing is shown,
       whatever the store would answer.
    3. A report is published: its own verdict, stored with it. The report is the canonical word, and it is there
       for good, so the page says what it says, also when the store has changed since.
    4. Otherwise the very decision a report would be made from now (_decide), with `live` as the report's route
       gives it: the page and a report asked for at this moment cannot disagree."""
    try:
        worker = evidence_persist.shared()
        mine = worker.settled(run_id)          # None: not this process's durable run; False: saves open; True: all ended
        if mine is False:
            return _said("saving")
        if worker.store is None or worker.kept(run_id) is False:
            return _said("not_kept")
        evidence_store.EvidenceStore.prefix(run_id)
        if mine is None and mark_of(run_id) != evidence_store.MARK:
            return _said("not_kept")             # no row, a demo's row, or a run from before evidence was kept
        published = worker.store.report_verdict(run_id)
        if published.state == "unavailable":
            return _said("unknown")
        if published.state == "stored":
            word = published.data.get("evidence")
            return _said(word, published.data.get("final") == "1") if word in ("complete", "failed", "stopped") else _said("unknown")
        instead, _record, word, final = _decide(run_id, live)
        if instead is None:
            return _said(word, final)
        if instead.state == "pending":
            return _said("saving")
        if instead.state == "not-saved":
            return _said("not_saved", final=False)
        return _said("unknown") if instead.state == "unavailable" else _said("not_kept")
    except (ValueError, AttributeError, TypeError):
        return _said("not_kept")                 # not a run's id
    except Exception as exc:  # noqa: BLE001 - a store, a database or an owner that cannot be asked decides nothing
        logger.error("REQ-481 the evidence state of run %s could not be read: %s", run_id, evidence_persist.cause_of(exc))
        return _said("unknown")


def _ended_unsaved(record, row):
    """Clause 7a: the copy the report is made from for a run whose row says it ended (completed or aborted) while
    only a record that is not final is stored, once the process that ran it is confirmed gone; None until then
    (and for any other row). When the stored steps are not exactly as many as the row counted, or the row's counts
    are not recorded, the copy says so: the report then cannot state the outcome from its evidence
    (backend/report.py). As many stored as counted is the only case in which the saved steps' own outcome stands."""
    if row is None or row["status"] not in ENDED or _writer_ended(row) != "gone":
        return None
    record = copy.deepcopy(record)
    record.finalize()
    record.finished_at = _epoch(row["finished_at"]) or record.finished_at
    counts = [row["summary"].get(word) for word in ("passed", "failed", "skipped", "errors")]
    if not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in counts):
        record.unsaved_steps = (None, None)        # how many steps the run had is not recorded: nothing can be said
    elif sum(counts) != len(record.steps):         # fewer stored than counted, or more: the two do not agree
        record.unsaved_steps = (max(sum(counts) - len(record.steps), 0), sum(counts))
    if getattr(record, "unsaved_steps", None):     # the overview states no result for the run either
        record.execution_summary = _saved_summary(
            record, "The run's steps are not all accounted for in this evidence, so no overall status is stated here.")
    return record
