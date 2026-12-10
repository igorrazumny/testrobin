"""REQ-594 step 6 part 5: the edge tool. make setup-edge ARGS="--to-origin | --to-alb [--retry] | --to-alb --without-owner <id>
--approved "<reference>" | --cancel <id> | --route-status", and for setup-edge.sh's and edge-check's own paths --hold,
--held-update and --release. Its contract: the step 6 edge route design (v .5); its code
design v3 (design v2 with the v3 amendments, agreed on 2026-12-06) and the fix design
(agreed 2026-12-06T18:28:38Z).

The commands themselves (--to-origin, --to-alb, --retry, --without-owner, --cancel) are deploy/aws/edge_commands.py;
this module holds the pieces they use. The record:
- One executor at a time: a kernel lock on ~/.testrobin/edge_routes/.executor.lock (its inode never changes), taken
  before any record is read and kept until the process ends. A helper that setup-edge.sh calls checks that it runs
  under the shell's own lock, on fd 9 (held_lock).
- One machine per operation: the record binds the sha256 of this machine's hardware identity. Another machine's
  unfinished operation is never resumed, retried, adopted, cancelled or released here, even with a copy of its record.
- The coordinator edge#route on the lifecycle table. Every write is ONE wire request (origin.once: the CLI's own
  retries off), conditioned on the id, the version read and, where it matters, the phase, and carries a fresh write
  mark `w`. A lost answer is settled by reading: our mark there means applied; another state without it means not
  applied, and it never can be; the same state is asked again with the SAME write, which applies at most once. A
  refusal after a lost answer settles nothing by itself.
- The local record ~/.testrobin/edge_routes/<id>.jsonl (0600 in a 0700 folder): its first line binds the account,
  region, table, distribution and machine; one fsynced line goes before every action and one after its outcome.
- What a send rests on is durable before it is recorded and sent (v .5): a frozen transaction and a request artifact
  are NEW files (publish: whole, fsynced with their folder), under a name never used before (next_number), so a file a
  crash left without its line is never written over and never taken for another; a folder's sync is done again in each
  process, whatever exists already.
- Every bound before every read and request (v .5): a stage with a bound (the owner watch's, the CloudFront passes', a
  validation's) runs inside bound(); bounded() comes before each read and each external request, nested ones and the
  served-certificate check's own calls included, and past the bound raises Bound (the run ends PENDING). Only
  settling() exempts: the outcome's note of a request already sent and the reads that settle its lost answer.
Standard library only; every AWS call goes through origin.py's aws_ entry, which the tests replace.
"""
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


edge_check = _load("edge_check_for_edge_route", HERE / "edge_check.py")  # find, read, send (one wire request from a file)
origin_ = edge_check.origin_                 # ONE origin.py for both: once(), its aws_ entry and its exceptions, the journal's World
shapes = _load("edge_shapes_for_edge_route", HERE / "edge_shapes.py")
commands = _load("commands_for_edge_route", HERE / "lifecycle" / "commands.py")
rehearsal_ = _load("edge_rehearsal_for_edge_route", HERE / "edge_rehearsal.py")   # v .6, section 12: the throwaway's binding
aws_, Refused, Unreadable = origin_.aws_, origin_.Refused, origin_.Unreadable
rec = commands.rec                                                       # DynamoDB's typed values
TABLE, REGION, KEY, INHIBIT = commands.TABLE, commands.REGION, "edge#route", "edge#inhibit"
STATE = Path.home() / ".testrobin" / "edge_routes"
TERMINAL = ("released", "done", "cancelled")
PHASES = ("claimed", "origin", "alb", "held", "returned-without-owner") + TERMINAL
BOUND = ("account", "region", "table", "distribution", "machine")
ID = re.compile(r"[0-9a-f]{32}")
CONFLICT = "ConditionalCheckFailedException"
REFUSALS = ("AccessDeniedException", "ValidationException", "ResourceNotFoundException", "UnrecognizedClientException")
TRIES = 3                                                                # a write asked again after a lost answer, at most


class Busy(Exception):
    """Another executor, another machine or another operation holds what this one needs; nothing was changed."""


class Fenced(Exception):
    """A resumed handoff that was never delivered and is fenced or void (contract section 3, v .5): recorded, and never
    sent again; a stage that still needs its intent issues a fresh one."""


class Moved(Exception):
    """A handoff tied to the intent#live sequence its admission read (a rehearsal's direct; contract section 12.7, v .7)
    whose sequence has passed with its delivery positively excluded: the payload is closed in the record and never sent
    again; the admission runs again whole before a fresh one."""


def say(text):
    print(text, flush=True)


# --- every bound before every read and request (contract section 2, v .5) -------------------------------------------

class Bound(Exception):
    """The bound of the stage now running has passed: nothing new was begun (the run ends PENDING)."""


_limits = []                                     # the bounds of the stages now running: (deadline, steady clock, what)
_settling = [0]                                  # above 0 while a request already begun is settled or recorded


@contextlib.contextmanager
def bound(deadline, steady, what):
    """A stage's bound: until the stage ends, however it ends, nothing new begins at or after `deadline` on the `steady`
    clock. A nested stage never extends the bound around it, and nothing after the stage inherits it."""
    if _limits:
        deadline = min(deadline, _limits[-1][0])
    _limits.append((deadline, steady, what))
    try:
        yield
    finally:
        _limits.pop()


def bounded():
    """Before each read and each external request: past the bound of the stage now running, Bound. Settling or
    recording a request already begun is exempt (settling)."""
    if _limits and not _settling[0]:
        deadline, steady, what = _limits[-1]
        if steady() >= deadline:
            raise Bound(f"the bound of {what} passed; nothing new was begun")


@contextlib.contextmanager
def settling():
    """Recording and settling a request already begun (its outcome's note, the reads that settle its lost answer): these
    alone may run past the bound; they never authorize a new route action or a resend."""
    _settling[0] += 1
    try:
        yield
    finally:
        _settling[0] -= 1


# --- durable files (contract section 3, v .5) -----------------------------------------------------------------------

_durable = set()                                 # the folders (and record files) this process has made durable


def _fsync_folder(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_folder(folder):
    """`folder` (0700) with its name durable: it and each folder above it up to the state's root's parent are fsynced
    once in this process, also when they existed already (an earlier run may have stopped before its sync). A folder
    made NOW is a change of its parent after any earlier sync of it: that parent is synced again, after the folder is
    made, and counts as synced only once that sync succeeded."""
    folder = Path(folder)
    top = STATE.parent.parent
    chain = [folder] + [p for p in folder.parents if p == top or top in p.parents]
    made = [p for p in chain if not p.exists()]
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for each in made:
        _durable.discard(each.parent)
    for each in chain:                           # the deepest first: each parent's sync comes after its new entries
        if each not in _durable:
            _fsync_folder(each)
            _durable.add(each)
    return folder


def publish(path, data):
    """A NEW file, whole and durable before anything rests on it: created 0600 and never over an existing name
    (FileExistsError), every byte written (a short write goes on), the file fsynced, then its folder."""
    path = Path(path)
    durable_folder(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_folder(path.parent)                   # its name, every time
    return path


def next_number(folder, stem, taken=(), first=1):
    """The number of a new file <stem>-<n>.json in `folder`: above every n in `taken` and every such file there, so no
    name is ever used twice, a file a crash left behind included."""
    pattern = re.compile(re.escape(stem) + r"-(\d+)\.json")
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    used = [int(m.group(1)) for m in map(pattern.fullmatch, names) if m] + [n for n in taken if _whole(n)]
    return max(used) + 1 if used else first


# --- one executor at a time --------------------------------------------------------------------------------------

def lock_path():
    return STATE / ".executor.lock"


def take_lock():
    """The executor's lock: its file descriptor, kept open (and so locked) until this process ends."""
    durable_folder(STATE)
    fd = os.open(lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Busy("another edge operation runs on this machine (its lock is held); nothing was changed") from None
    return fd


def held_lock(fd=9):
    """For a helper of setup-edge.sh: `fd` is open on the lock file itself and its lock is this open description's, the
    shell's; anything else refuses. Re-locking the same description succeeds; another holder's lock does not."""
    try:
        here, there = os.fstat(fd), os.stat(lock_path())
    except OSError:
        raise Busy(f"this helper runs only under the shell's edge lock on fd {fd}; nothing was changed") from None
    if (here.st_dev, here.st_ino) != (there.st_dev, there.st_ino):
        raise Busy(f"fd {fd} is not the edge lock's file; nothing was changed")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Busy("the edge lock is held by another executor; nothing was changed") from None
    return fd


# --- one machine per operation -----------------------------------------------------------------------------------

def machine(run=subprocess.run, machine_id=Path("/etc/machine-id")):
    """The sha256 of this machine's hardware identity (macOS: ioreg's IOPlatformUUID; elsewhere /etc/machine-id). The raw
    identity is never stored. One that cannot be read refuses: nothing stands in for it."""
    try:
        out = run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True, timeout=30).stdout or ""
    except (OSError, subprocess.SubprocessError):
        out = ""
    found = re.search(r'"IOPlatformUUID" = "([0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})"', out)
    raw = found.group(1).upper() if found else ""
    if not raw:
        try:
            raw = machine_id.read_text().strip()
        except OSError:
            raw = ""
        raw = raw if re.fullmatch(r"[0-9a-f]{32}", raw) else ""
    if not raw:
        raise Refused("this machine's identity cannot be read (ioreg's IOPlatformUUID, or /etc/machine-id); nothing was changed")
    return hashlib.sha256(raw.encode()).hexdigest()


# --- the local record --------------------------------------------------------------------------------------------

class Record:
    """~/.testrobin/edge_routes/<id>.jsonl: one fsynced JSON line per action and per outcome; the first line binds."""

    def __init__(self, ident):
        if not isinstance(ident, str) or not ID.fullmatch(ident):
            raise Refused(f"{ident!r} is no operation id (32 hex digits); nothing was changed")
        self.ident, self.path = ident, STATE / f"{ident}.jsonl"

    def lines(self):
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise Unreadable(f"the record {self.path} cannot be read ({type(exc).__name__}); nothing was changed") from None
        try:
            lines = [json.loads(line) for line in text.splitlines() if line.strip()]
        except ValueError:
            raise Unreadable(f"the record {self.path} is not this tool's; nothing was changed") from None
        if not all(isinstance(line, dict) for line in lines):
            raise Unreadable(f"the record {self.path} is not this tool's; nothing was changed")
        return lines

    def add(self, **line):
        durable_folder(STATE)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            view = memoryview((json.dumps(dict(line, written=time.time()), sort_keys=True) + "\n").encode())
            while view:                          # a short write goes on
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        if self.path not in _durable:            # the file's name too, once in this process, whatever exists already
            _fsync_folder(STATE)
            _durable.add(self.path)

    def bound(self):
        first = (self.lines() or [{}])[0]
        return first.get("bound") if first.get("what") == "acquire" else None


# --- the coordinator ---------------------------------------------------------------------------------------------

def _whole(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def form(item):
    """Why edge#route as read is not of this tool's form; None when it is."""
    bound = item.get("bound")
    if not (_whole(item.get("version")) and item["version"] >= 1 and isinstance(item.get("id"), str) and ID.fullmatch(item["id"])
            and item.get("phase") in PHASES and isinstance(item.get("direction"), str) and item["direction"]
            and isinstance(item.get("handoffs"), list) and isinstance(item.get("groups"), list)
            and isinstance(item.get("w"), str) and ID.fullmatch(item["w"])):
        return "its version, id, phase, direction, handoffs, groups or write mark"
    return bound_form(bound)


def bound_form(bound):
    """Why a binding is not of this tool's form; None when it is (v .6, section 12.2): production's names exactly the
    account, region, table, distribution and machine; a rehearsal's adds its run and its profile's digest, both of their
    forms. A member present in any other form is unreadable, never taken for production."""
    extra = set(bound) - set(BOUND) if isinstance(bound, dict) else set()
    if not (isinstance(bound, dict) and set(BOUND) <= set(bound) and all(isinstance(bound[k], str) and bound[k] for k in BOUND)):
        return "its binding (account, region, table, distribution, machine)"
    if extra and not (extra == {"rehearsal", "profile"} and isinstance(bound["rehearsal"], str) and rehearsal_.RUN.fullmatch(bound["rehearsal"])
                      and isinstance(bound["profile"], str) and rehearsal_.DIGEST.fullmatch(bound["profile"])):
        return "its rehearsal binding (the run and the profile's digest)"
    return None


def coordinator():
    """(version, item) of edge#route, strongly consistent; (0, None) when DynamoDB says it does not exist."""
    bounded()
    rc, out, err = aws_.aws("dynamodb", "get-item", "--table-name", TABLE, "--region", REGION, "--key", json.dumps({"pk": {"S": KEY}}),
                            "--consistent-read", "--output", "json")
    if rc != 0:
        raise Unreadable(f"edge#route could not be read ({aws_.first_line(err)}); nothing was concluded")
    if not out.strip():                          # the AWS CLI prints nothing for a missing item
        return 0, None
    try:
        item = {k: rec.plain(v) for k, v in json.loads(out)["Item"].items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Unreadable("edge#route answered in another shape; nothing was concluded") from None
    why = form(item)
    if why:
        raise Unreadable(f"edge#route is not of this tool's form ({why}); nothing was concluded")
    return item["version"], item


def write(update, condition, names, values):
    """ONE conditional UpdateItem of edge#route, one wire request: ("ok" | "conflict" | "refused" | "unknown", detail).
    The bound is checked at the request itself, after any local note before it."""
    bounded()
    rc, _, err = origin_.once("dynamodb", "update-item", "--table-name", TABLE, "--region", REGION, "--key", json.dumps({"pk": {"S": KEY}}),
                              "--update-expression", update, "--condition-expression", condition,
                              "--expression-attribute-names", json.dumps(names), "--expression-attribute-values", json.dumps(values))
    if rc == 0:
        return "ok", None
    code = aws_.code_of(err, "UpdateItem")
    if code == CONFLICT:
        return "conflict", code
    return ("refused", code) if code in REFUSALS else ("unknown", code or aws_.first_line(err))


def settled(record, what, sets, condition, names=None, values=None, appends=None):
    """The write `sets` (and list appends) until its outcome is known: "ok" when ours is there, "conflict" when it is not
    and never can be; Refused when it was refused with nothing lost before; Unreadable when it stays unresolved. Each
    attempt and each outcome is in the record first."""
    mark = sets["w"]
    names = dict(names or {}, **{f"#{k}": k for k in list(sets) + list(appends or {})})
    values = dict(values or {}, **{f":{k}": rec.typed(v) for k, v in sets.items()}, **{f":{k}": rec.typed(v) for k, v in (appends or {}).items()})
    update = "SET " + ", ".join([f"#{k} = :{k}" for k in sets] + [f"#{k} = list_append(#{k}, :{k})" for k in appends or {}])
    lost = False
    for _ in range(TRIES):
        bounded()                                # each ask is a request of its own (exempt only while settling)
        record.add(what=f"{what} asked", mark=mark, condition=condition)
        outcome, detail = write(update, condition, names, values)
        if outcome == "unknown" or (outcome == "refused" and lost) or outcome == "conflict":
            lost = lost or outcome == "unknown"
            with settling():                     # the read that settles this write's answer
                _, item = coordinator()
            if item is not None and item.get("w") == mark:
                record.add(what=what, outcome="ok", mark=mark, settled_by="its mark read back")
                return "ok"
            if outcome == "conflict":
                record.add(what=what, outcome="conflict", mark=mark)
                return "conflict"
            if outcome == "refused":
                break                            # a refusal after a lost answer settles nothing by itself
            continue                             # the same write once more: it applies at most once
        record.add(what=what, outcome=outcome, mark=mark, detail=detail)
        if outcome == "refused":
            raise Refused(f"DynamoDB refused the write of edge#route ({detail}); nothing of it was applied")
        return outcome
    record.add(what=what, outcome="unresolved", mark=mark)
    raise Unreadable(f"the write of edge#route ({what}) stays without a known outcome; the record {record.path} holds it: run the same command again")


class Operation:
    """An operation this machine owns: its id, its local record and the coordinator's state it last wrote or read."""

    def __init__(self, record, version, item):
        self.ident, self.record, self.version, self.item = record.ident, record, version, item


def acquire(direction, bound, by, now):
    """ONE conditional write: edge#route absent, or terminal with the version read. A fresh id, phase claimed, the binding.
    A rehearsal's binding acquires together with the inhibitor's SET, in one transaction (v .6, section 12.3)."""
    if "rehearsal" in bound:
        return acquire_inhibiting(direction, bound, by, now)
    version, item = coordinator()
    if item is not None and item["phase"] not in TERMINAL:
        raise Busy(f"edge#route is held by operation {item['id']} ({item['phase']}, {item['direction']}); nothing was changed")
    record = Record(uuid.uuid4().hex)
    record.add(what="acquire", bound=bound, direction=direction, version=version, by=by)      # the first line binds
    sets = {"version": version + 1, "id": record.ident, "phase": "claimed", "direction": direction, "handoffs": [], "groups": [],
            "at": now, "by": by, "bound": bound, "w": uuid.uuid4().hex}
    if item is None:
        outcome = settled(record, "acquire", sets, "attribute_not_exists(#pk)", {"#pk": "pk"})
    else:
        outcome = settled(record, "acquire", sets, "#phase IN (:t0, :t1, :t2) AND #version = :v", None,
                          {":v": rec.typed(version), **{f":t{i}": rec.typed(p) for i, p in enumerate(TERMINAL)}})
    if outcome != "ok":
        raise Busy("another operation acquired edge#route first; nothing was changed")
    return Operation(record, version + 1, dict(sets))


def resume(ident, bound):
    """The operation `ident` as this machine left it: its own record bound to the same account, region, table,
    distribution and machine, and the coordinator's current operation with the same id and machine. A rehearsal
    operation's unresolved paired writes (its acquisition, its done and clear) are settled first by section 12.3's rules:
    a frozen acquisition whose answer was lost can otherwise still apply after a cancel or a resume was refused. One that
    settles superseded with the coordinator not this operation's is said unconfirmed, never "never acquired"."""
    record = Record(ident)
    if record.bound() is None:
        raise Busy(f"operation {ident} has no record of its own on this machine; nothing was changed")
    if record.bound() != bound:
        raise Busy(f"operation {ident} is bound to another account, region, table, distribution or machine; nothing was changed")
    acquired = "ok"
    if isinstance(bound, dict) and bound.get("rehearsal") is not None:      # v .7, section 12.7: a named operation's own paired writes are
        for what in PAIRED:                                                  # settled under its verified binding BEFORE ownership is read
            pending = unresolved(record, what)
            if pending:
                settle_paired(record, what, Path(pending["path"]), pending["mark"], pending["versions"], lost=True, read_first=True)
        said = [line.get("outcome") for line in record.lines() if line.get("what") == "acquisition"]
        acquired = said[-1] if said else "ok"                                # as the record holds it: the same words on every later command
    version, item = coordinator()
    if acquired == "superseded" and (item is None or item["id"] != ident):
        raise Busy(f"operation {ident}'s acquisition: outcome unconfirmed ({acquired}); it cannot apply now; there is no current claim to "
                   f"cancel or resume (edge#route's operation now: {item['id'] if item else 'none'}); nothing was changed")
    if item is None or item["id"] != ident:
        raise Busy(f"operation {ident} is not edge#route's operation now ({item['id'] if item else 'none'}); nothing was changed")
    if item["bound"] != bound:
        raise Busy(f"edge#route's operation {ident} belongs to another machine or binding; it is never taken over here")
    return Operation(record, version, item)


def change(op, phase, now, allowed, **more):
    """A phase write of `op`, conditioned on its id, the version it read and a phase in `allowed`."""
    sets = {"version": op.version + 1, "phase": phase, "at": now, "w": uuid.uuid4().hex, **more}
    outcome = settled(op.record, f"phase {phase}", sets, "#id = :id AND #version = :v AND #phase IN (" + ", ".join(f":p{i}" for i in range(len(allowed))) + ")",
                      {"#id": "id", "#version": "version", "#phase": "phase"},
                      {":id": rec.typed(op.ident), ":v": rec.typed(op.version), **{f":p{i}": rec.typed(p) for i, p in enumerate(allowed)}})
    if outcome != "ok":
        raise Busy(f"edge#route moved under operation {op.ident} (another write came first); nothing more was changed: read --route-status")
    op.version, op.item = op.version + 1, dict(op.item, **sets)
    return op


def groups_of(entries):
    """The request groups from the coordinator's entries (attempt, outcome, closed; appended in that order): one group
    per ETag, its members with their outcomes (None while unknown), and why it was closed (None while open)."""
    groups = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        group = groups.setdefault(entry.get("etag"), {"etag": entry.get("etag"), "members": [], "closed": None})
        if entry.get("kind") == "attempt":
            group["members"].append(dict(entry, outcome=None))
        elif entry.get("kind") == "outcome":
            for member in group["members"]:
                if member.get("n") == entry.get("n"):
                    member["outcome"] = entry.get("outcome")
        elif entry.get("kind") == "closed":
            group["closed"] = entry.get("why")
    return list(groups.values())


def settled_group(group):
    """A request group is settled when it is closed: another ETag was read after it, or CloudFront refused every member."""
    return group.get("closed") is not None or bool(group.get("members") and all(m.get("outcome") == "refused" for m in group["members"]))


def cancel(ident, bound, now):
    """--cancel: only an operation still claimed, with no handoff and no request group (section 4)."""
    op = resume(ident, bound)
    if op.item["phase"] != "claimed" or op.item["handoffs"] or op.item["groups"]:
        raise Busy(f"operation {ident} is {op.item['phase']} with {len(op.item['handoffs'])} handoff(s) and {len(op.item['groups'])} request group(s): "
                   "it is finished by its own run, never cancelled")
    return change(op, "cancelled", now, ("claimed",))


def _item(pk):
    """An item of the lifecycle table as plain Python, strongly consistent; None when DynamoDB says it does not exist."""
    bounded()
    rc, out, err = aws_.aws("dynamodb", "get-item", "--table-name", TABLE, "--region", REGION, "--key", json.dumps({"pk": {"S": pk}}),
                            "--consistent-read", "--output", "json")
    if rc != 0:
        raise Unreadable(f"{pk} could not be read ({aws_.first_line(err)}); nothing was concluded")
    if not out.strip():
        return None
    try:
        return {k: rec.plain(v) for k, v in json.loads(out)["Item"].items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Unreadable(f"{pk} answered in another shape; nothing was concluded") from None


def receipt_of(intent):
    """The sequence a handoff's intent was given when its receipt is there, None when DynamoDB says it is not. A receipt of
    another intent under the same id stops everything: an id collision is never a delivery (commands.receipt's rule)."""
    found = _item(f"receipt#{intent['id']}")
    if found is None:
        return None
    if not (all(found.get(k) == v for k, v in intent.items()) and found.get("mode") == commands.LIVE_MODE
            and found.get("item") == commands.LIVE_ITEM and _whole(found.get("seq"))):
        raise Refused(f"receipt#{intent['id']} holds another intent; nothing more is sent")
    return found["seq"]


REASONS = ("None", "ConditionalCheckFailed", "TransactionConflict", "ThrottlingError", "ProvisionedThroughputExceeded", "ValidationError")


def sent(path, count=3):
    """ONE TransactWriteItems from a stored file, one wire request: ("committed" | "cancelled" | "refused" | "unknown", detail);
    the cancellation's reasons by position, only when there are exactly `count` known ones (otherwise unknown): three
    for a handoff, two for a coordinator transition paired with the inhibitor (v .6)."""
    bounded()                                    # every send, a resend of the same frozen transaction included
    rc, _, err = origin_.once("dynamodb", "transact-write-items", "--region", REGION, "--transact-items", f"file://{path}")
    if rc == 0:
        return "committed", None
    cancelled = re.search(r"\(TransactionCanceledException\).*?\[([^\]]*)\]", err, re.S)
    if cancelled:
        reasons = [r.strip() for r in cancelled.group(1).split(",")]
        return ("cancelled", reasons) if len(reasons) == count and all(r in REASONS for r in reasons) else ("unknown", f"cancellation reasons {reasons}")
    code = aws_.code_of(err, "TransactWriteItems")
    return ("refused", code) if code in REFUSALS else ("unknown", code or aws_.first_line(err))


def intent_of(logical):
    """The intent a handoff's logical payload writes on intent#live; its id is the payload's receipt."""
    token, leave = logical.get("token"), logical.get("leave")
    return {"kind": logical["kind"], "at": logical["at"], "by": logical["by"], "id": logical["receipt"], "epoch": logical["epoch"], "gen": logical["gen"],
            **({"for": token["seq"], "token": token} if token is not None else {}), **({"leave": leave} if leave is not None else {})}


def pending_handoffs(op):
    """The logical payloads of op's record that the coordinator does not hold and that are not resolved as fenced or
    void, in order (contract section 3, v .5)."""
    held = {h.get("receipt") for h in op.item.get("handoffs") or [] if isinstance(h, dict)}
    lines = op.record.lines()
    ended = {line.get("receipt") for line in lines if line.get("what") in ("handoff fenced", "handoff void")}
    return [line["logical"] for line in lines if line.get("what") == "handoff" and isinstance(line.get("logical"), dict)
            and line["logical"].get("receipt") not in held | ended]


def attempts_of(lines, receipt):
    """The recorded attempts (frozen transactions) of the handoff `receipt`, in order."""
    return [line for line in lines if line.get("what") == "handoff attempt" and line.get("receipt") == receipt]


def intent_only(outcome, detail):
    """An attempt cancelled by intent#live's condition ALONE (another operator's write came first): definitively
    unapplied, and so is every earlier attempt of its payload, whose sequence intent#live has passed. The contract's one
    case for a successor attempt (the same payload and version, the sequence read again). Any other cancellation (a
    conflict, a throttle) says nothing of an earlier attempt: the SAME frozen transaction is sent again."""
    return outcome == "cancelled" and detail == ["ConditionalCheckFailed", "None", "None"]


def resolve(op, logical):
    """A resumed handoff of op's record, resolved before anything is sent (contract section 3, v .5), against the
    version its attempts were frozen at, never the record's current one, and the coordinator's history:
    ("delivered", seq) on positive evidence (its receipt, or its payload in the history); ("live", attempt) while the
    coordinator still reads the version of its last attempt: that attempt is sent again exactly as frozen, or, after a
    cancellation by intent#live's condition alone, the next attempt of the same payload at that version (attempt None);
    ("fenced", None) when the coordinator is past every attempt's version without it; ("void", None) when it never had a
    recorded attempt (a transaction file without its line is void with it, and its name is never used again). Fenced
    and void are recorded: that payload is never sent again."""
    receipt, lines = logical["receipt"], op.record.lines()
    tried = attempts_of(lines, receipt)
    with settling():                             # the reads that settle an earlier run's request
        seq = receipt_of(intent_of(logical))
        version, item = coordinator()
    if item is None or item["id"] != op.ident:
        raise Busy(f"edge#route is not operation {op.ident}'s now ({item['id'] if item else 'none'}); nothing was sent")
    op.version, op.item = version, item
    if seq is None:
        held = [h for h in item["handoffs"] if isinstance(h, dict) and h.get("receipt") == receipt]
        seq = held[0].get("seq") if held else None
    if seq is not None:
        op.record.add(what="handoff delivered", receipt=receipt, seq=seq, settled_by="its receipt or the coordinator's history")
        return "delivered", seq
    if not tried:
        op.record.add(what="handoff void", receipt=receipt, kind=logical["kind"], version=version)
        return "void", None
    frozen_at = [line.get("v") for line in tried]
    if not all(_whole(v) for v in frozen_at):
        raise Unreadable(f"the attempts of the {logical['kind']} handoff {receipt} do not name their versions; nothing was sent")
    if version > max(frozen_at):
        op.record.add(what="handoff fenced", receipt=receipt, kind=logical["kind"], version=version, frozen_at=max(frozen_at))
        return "fenced", None
    if version != tried[-1]["v"]:
        raise Unreadable(f"edge#route reads the version {version}, not the {tried[-1]['v']} the {logical['kind']} handoff was frozen at; nothing was sent")
    at = max(i for i, line in enumerate(lines) if line.get("what") == "handoff attempt" and line.get("receipt") == receipt)
    outcomes = [line for line in lines[at + 1:] if line.get("what") == "handoff outcome" and line.get("receipt") == receipt]
    if outcomes and intent_only(outcomes[-1].get("outcome"), outcomes[-1].get("detail")):
        return "live", None
    return "live", tried[-1]


def closed(op, logical, tied):
    """A tied payload whose sequence has passed with its delivery positively excluded: closed durably (as void: never
    sent again, its receipt never used again), then Moved."""
    op.record.add(what="handoff void", receipt=logical["receipt"], kind=logical["kind"], tied=tied,
                  why="the intent#live sequence its admission read has passed, and neither its receipt nor the coordinator's history holds it")
    raise Moved(f"the {logical['kind']} handoff {logical['receipt']} was tied to the intent#live sequence {tied}, which another intent has passed: nothing of it "
                "was applied and it is closed, never sent again; the admission is read again before a fresh one")


def tied_of(record, receipt):
    """The intent#live sequence the handoff `receipt` is tied to (durable with its payload), or None for an ordinary one."""
    found = [line.get("tied") for line in record.lines() if line.get("what") == "handoff" and (line.get("logical") or {}).get("receipt") == receipt]
    return found[0] if found else None


def handoff(op, kind, epoch, gen, now, by, phases, token=None, leave=None, attempts=5, logical=None, at_seq=None):
    """One route intent delivered to the owner, fenced in its own transaction (contract section 3, v .5): intent#live, its
    receipt, and edge#route's Update conditioned on this id, the version read and a phase in `phases`, appending the
    logical payload with the delivering attempt's sequence. Returns the delivered sequence.
    A FRESH payload is in the record before its first send. Each attempt's whole transaction is a NEW durable file
    (publish), recorded before its send and never rebuilt; every attempt of one payload is conditioned on ONE version.
    Positive evidence (the receipt, the coordinator's history) comes before any negative conclusion.
    `logical`, a payload already in the record (a resumed handoff), is resolved first (resolve): delivered returns its
    sequence; fenced or void raise Fenced; live sends its frozen attempt again EXACTLY, or the next attempt of the same
    payload at that same version.
    `at_seq` TIES a fresh payload to the intent#live sequence its admission read (a rehearsal's direct; section 12.7,
    v .7), durably, with the payload: its one transaction is conditioned on exactly that sequence, on the first send and
    on every recovery, and it NEVER takes the successor attempt at a new sequence. Once the sequence has passed with
    delivery positively excluded (the receipt and the history read first), the payload is closed in the record and
    Moved is raised: the caller's admission runs again before a fresh payload."""
    if at_seq is not None and not _whole(at_seq):
        raise Unreadable("the sequence the admission read is of another shape; nothing was sent")
    if at_seq is not None:
        bounded()                                # v .8: past the run's one deadline no new payload is even formed
    if logical is None:
        now = round(float(now), 3)              # as typed() stores it: the receipt is compared field by field
        logical = {"receipt": uuid.uuid4().hex, "kind": kind, "at": now, "by": by, "epoch": epoch, "gen": gen,
                   **({"token": token, "for": token["seq"]} if token is not None else {}), **({"leave": leave} if leave is not None else {})}
        op.record.add(what="handoff", logical=logical, **({} if at_seq is None else {"tied": at_seq}))
        frozen, lost, tied = None, False, at_seq
    else:
        tied = tied_of(op.record, logical["receipt"])
        state, frozen = resolve(op, logical)
        if state == "delivered":
            return frozen
        if state != "live":
            raise Fenced(f"the {logical['kind']} handoff {logical['receipt']} was never delivered and is {state}: it is never sent again")
        if tied is not None and frozen is None:  # its last outcome was the sequence-only cancellation and the run stopped before closing it
            closed(op, logical, tied)
        lost = True                              # an earlier attempt's outcome is not known here: a refusal settles nothing
    receipt, kind, intent = logical["receipt"], logical["kind"], intent_of(logical)
    v, folder = op.version, STATE / op.ident

    def delivered():                             # the reads that settle a sent attempt's answer: past the bound too
        with settling():
            seq = receipt_of(intent)
            if seq is None:
                _, item = coordinator()
                done = [h for h in (item or {}).get("handoffs") or [] if isinstance(h, dict) and h.get("receipt") == receipt]
                seq = done[0].get("seq") if done and item.get("id") == op.ident else None
            return seq

    for _ in range(attempts):
        if frozen is not None:                   # unresolved at its own version: the SAME request again, never rebuilt
            path, seq = Path(frozen["path"]), frozen["seq"] - 1
            mark = json.loads(path.read_text())[-1]["Update"]["ExpressionAttributeValues"][":w"]["S"]
            frozen = None
            op.record.add(what="handoff attempt again", receipt=receipt, seq=seq + 1, v=v, path=str(path))
        else:
            if tied is not None:                 # exactly the sequence the admission judged: never read again here
                seq = tied
            else:
                live = _item(commands.LIVE_ITEM) or {}
                seq = live.get("seq", 0) if "seq" in live else 0
            if not _whole(seq):
                raise Unreadable("intent#live holds a sequence of another shape; nothing was sent")
            mark = uuid.uuid4().hex
            coordination = {"Update": {"TableName": TABLE, "Key": {"pk": {"S": KEY}},
                                       "UpdateExpression": "SET #version = :v1, #w = :w, #handoffs = list_append(#handoffs, :h)",
                                       "ConditionExpression": "#id = :id AND #version = :v AND #phase IN (" + ", ".join(f":p{i}" for i in range(len(phases))) + ")",
                                       "ExpressionAttributeNames": {"#version": "version", "#w": "w", "#handoffs": "handoffs", "#id": "id", "#phase": "phase"},
                                       "ExpressionAttributeValues": {":v1": rec.typed(v + 1), ":w": rec.typed(mark), ":v": rec.typed(v),
                                                                     ":id": rec.typed(op.ident), ":h": rec.typed([dict(logical, seq=seq + 1)]),
                                                                     **{f":p{i}": rec.typed(p) for i, p in enumerate(phases)}}}}
            items = commands.transaction(intent, seq, None, live=True) + [coordination]
            taken = [int(m.group(1)) for line in attempts_of(op.record.lines(), receipt) if (m := re.search(r"-(\d+)\.json$", str(line.get("path"))))]
            path = publish(folder / f"handoff-{receipt}-{next_number(folder, f'handoff-{receipt}', taken, first=0)}.json", json.dumps(items).encode())
            op.record.add(what="handoff attempt", receipt=receipt, seq=seq + 1, v=v, path=str(path))
        for resend in range(TRIES):
            outcome, detail = sent(path)
            op.record.add(what="handoff outcome", receipt=receipt, seq=seq + 1, outcome=outcome, detail=detail)
            if outcome == "committed":
                op.version, op.item = v + 1, dict(op.item, handoffs=list(op.item.get("handoffs") or []) + [dict(logical, seq=seq + 1)], w=mark)
                return seq + 1
            given = delivered() if (lost or outcome != "refused") else None
            if given is not None:                # positive evidence, whatever this attempt answered
                with settling():
                    op.version, op.item = coordinator()
                op.record.add(what="handoff delivered", receipt=receipt, seq=given, settled_by="its receipt or the coordinator's history")
                return given
            if outcome == "refused":
                if lost:
                    raise Unreadable(f"the handoff {kind} stays unresolved (a refusal after a lost answer settles nothing): run the same command again")
                raise Refused(f"DynamoDB refused the handoff {kind} ({detail}); nothing of it was applied")
            if outcome == "cancelled":
                if detail[2] == "ConditionalCheckFailed":                 # the coordinator's condition: every attempt (all at v) fenced
                    op.record.add(what="handoff fenced", receipt=receipt, kind=kind, frozen_at=v)
                    raise Busy(f"edge#route moved under operation {op.ident} before the handoff {kind} was applied (fenced); read --route-status")
                if intent_only(outcome, detail):
                    if tied is not None:         # the admitted sequence has passed; delivered() above found no receipt and no history
                        closed(op, logical, tied)
                    break                        # intent#live passed every attempt's sequence: the successor reads it again
                continue                         # another cancellation: this send applied nothing, an earlier one may: the SAME transaction again
            lost = True                          # unknown: the SAME frozen transaction again (within the bound); it applies at most once
            with settling():
                version, item = coordinator()
            if item is not None and version > v and not any(isinstance(h, dict) and h.get("receipt") == receipt for h in item.get("handoffs") or []):
                op.record.add(what="handoff fenced", receipt=receipt, kind=kind, version=version, frozen_at=v)
                raise Busy(f"edge#route moved past this attempt's version without the handoff {kind} (fenced); read --route-status")
        else:
            raise Unreadable(f"the handoff {kind} stays without a known outcome; the record {op.record.path} holds it: run the same command again")
    raise Busy(f"the handoff {kind} met another operator's write {attempts} times in a row; nothing of it was applied: run it again")


# --- the request groups (contract section 5; design v3, section 5) ------------------------------------------------

def note_group(op, entry, now):
    """An entry of op's request groups in the coordinator: ONE conditional write on its id, version and phase."""
    sets = {"version": op.version + 1, "at": now, "w": uuid.uuid4().hex}
    outcome = settled(op.record, f"group {entry['kind']}", sets, "#id = :id AND #version = :v AND #phase = :p",
                      {"#id": "id", "#version": "version", "#phase": "phase"},
                      {":id": rec.typed(op.ident), ":v": rec.typed(op.version), ":p": rec.typed(op.item["phase"])}, appends={"groups": [entry]})
    if outcome != "ok":
        raise Busy(f"edge#route moved under operation {op.ident} before its request group's {entry['kind']} was written; nothing more was sent")
    op.version, op.item = op.version + 1, dict(op.item, **sets, groups=list(op.item.get("groups") or []) + [entry])


def store(op, etag, n, config):
    """The request's artifact, a NEW durable file (publish) under its own number, before its attempt is authorized:
    (path, sha256). It carries the origin header's value, so it never leaves this machine's own folder."""
    data = json.dumps(config).encode()
    return publish(STATE / op.ident / f"{etag}-{n}.json", data), hashlib.sha256(data).hexdigest()


def next_member(op, etag):
    """The number of the next member of the group of `etag` (contract section 3, v .5): above every member the
    coordinator holds at that ETag and every artifact of it in the operation's folder, so an artifact stored and never
    authorized is left as it is, and an authorized one is never written over."""
    taken = [m.get("n") for g in groups_of(op.item.get("groups")) if g["etag"] == etag for m in g["members"]]
    return next_number(STATE / op.ident, str(etag), taken)


def attempt(op, distribution, etag, n, source, target, path, digest, now):
    """One member of the group of `etag`: authorized in the coordinator before its dispatch, the stored artifact's digest
    verified, ONE wire request (edge_check.send), its outcome written after. ("accepted" | "refused" | "unknown", detail)."""
    try:
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest:
            raise Refused(f"the stored request {path} is not the one recorded (its digest differs); nothing is sent")
    except OSError:
        raise Refused(f"the stored request {path} cannot be read; nothing is sent") from None
    bounded()                                    # no authorization past the bound (v .5)
    op.record.add(what="group attempt", etag=etag, n=n, digest=digest, path=str(path))
    note_group(op, {"kind": "attempt", "etag": etag, "n": n, "source": source, "target": target, "digest": digest, "artifact": str(path), "at": now}, now)
    bounded()                                    # and no send
    outcome, detail = edge_check.send(distribution, etag, path)
    with settling():                             # a request already sent: its outcome is recorded, past the bound too
        op.record.add(what="group outcome", etag=etag, n=n, outcome=outcome, detail=detail)
        note_group(op, {"kind": "outcome", "etag": etag, "n": n, "outcome": outcome, "detail": detail, "at": now}, now)
    return outcome, detail


def move(op, distribution, wanted, now, before_send=None, settle_only=False):
    """ONE pass toward the shape `wanted` ("origin" | "alb"): ("done", ETag) | ("pending", why) | ("progress", what),
    or ("settled", ETag) with settle_only once no group of the record is open. The open group is settled first, before
    anything is built from the configuration as read now. before_send() runs right before every send, a replay of a
    stored request included (a send keeps its preflights; design v3's reading), and stops it by raising."""
    bounded()
    status, etag, config = dist_read(distribution)             # by the binding's profile (v .6): production's or the throwaway's
    for group in groups_of(op.item.get("groups")):
        if settled_group(group):
            continue
        if etag != group["etag"]:
            note_group(op, {"kind": "closed", "etag": group["etag"], "why": f"another ETag read: {etag}", "at": now}, now)
            return "progress", f"the request group of ETag {group['etag']} is closed: the distribution has ETag {etag}"
        if dist_shape(config) == wanted:
            return "pending", f"the {wanted} shape is there at ETag {etag} while a request of its group is unresolved: it waits"
        first = group["members"][0]
        if shapes.fingerprint(config) != first["source"]:
            raise Refused(f"the distribution at ETag {etag} is neither the group's source nor its wanted shape; nothing is sent")
        if before_send:
            before_send()
        n = next_member(op, etag)                               # the source shape at the same ETag: the STORED request again
        outcome, detail = attempt(op, distribution, etag, n, first["source"], first["target"], first["artifact"], first["digest"], now)
        return "progress", f"the stored request was sent again against ETag {etag}: {outcome} ({detail})"
    if settle_only:
        return "settled", etag
    shape = dist_shape(config)
    if shape == wanted:
        return ("done", etag) if status == "Deployed" else ("pending", f"the {wanted} shape is there; the distribution is {status}")
    if status != "Deployed":
        return "pending", f"the distribution is {status}, not Deployed; nothing is sent"
    if shape == "other":
        raise Refused("the distribution holds neither of this tool's shapes (make setup-edge ARGS=\"--route-status" + (" --rehearsal" if profile().rehearsal is not None else "") + "\"); nothing is sent")
    if before_send:
        before_send()
    target = shapes.to_origin(config) if wanted == "origin" else shapes.to_alb(config)
    n = next_member(op, etag)                                   # after a group refused whole, or an artifact a crash left
    path, digest = store(op, etag, n, target)
    outcome, detail = attempt(op, distribution, etag, n, shapes.fingerprint(config), shapes.fingerprint(target), path, digest, now)
    return "progress", f"the {wanted} shape was asked against ETag {etag}: {outcome} ({detail})"


# --- the preflights (contract section 6; design v3, section 6) -----------------------------------------------------

WAKE_PAGE = "https://app.testrobin.ai/_wake/page"


def name_current(name, address, world=None):
    """Read only (the mover is never stepped): why the name is NOT live at `address` by the proof `name` {revision, claim,
    id}: the mover's whole journal, with no change open; its published revision, claim and id the proof's and its
    address `address`; Route 53's current pair exactly that; that change INSYNC. None when all of it holds. Each of its
    reads, the journal world's own (its zone), comes within the bound (v .5)."""
    if world is None:
        bounded()
    env = world or origin_.World()
    bounded()
    version, journal = env.load()
    why = origin_.mover.unsound(env, version, journal)
    if why:
        return f"the mover's journal is not whole ({why})"
    if (journal or {}).get("open") is not None:
        return "the mover's journal holds an open change"
    published = (journal or {}).get("published") or {}
    if not isinstance(name, dict) or (published.get("rev"), published.get("claim"), published.get("id")) != (name.get("revision"), name.get("claim"), name.get("id")):
        return f"the published revision {published.get('rev')} with its claim and change id is not the proof's {(name or {}).get('revision')}"
    if not address or published.get("address") != address:
        return f"the name is published at {published.get('address')}, not live at {address}"
    bounded()
    now = origin_.mover.canonical(env.name, env.listing())
    if (now.get("txt"), now.get("address")) != (published.get("txt"), published.get("address")):
        return "Route 53's current pair is not the published revision's (a drift)"
    bounded()
    status = env.change_status(published.get("id"))
    return None if status == "INSYNC" else f"the published change {published.get('id')} reads {status}, not INSYNC"


def owner_state():
    """(owner_version, state) of the owner by the store's own reading (commands.owner_now); Unreadable otherwise."""
    bounded()
    try:
        return commands.owner_now()
    except commands.Unknown as unknown:
        raise Unreadable(f"the owner's state could not be read ({unknown}); nothing was concluded") from None


def token_problem(state):
    """Why the owner offers no token to move the edge to: awake, route prepared, the token whole (route_state) naming
    the bound task, start, definition and address, of the owner's epoch and generation. None when it does."""
    owner = commands.lifecycle_modules()[1]
    if state is None:
        return "no owner is active"
    try:
        r = owner.route_state(state)
    except owner.Unreadable as bad:
        return f"the owner's route is not of its form ({bad})"
    token = r["prepared"]
    if state.get("phase") != "awake" or r["route"] != "prepared" or r["route_work"] is not None or token is None:
        return f"the owner is {state.get('phase')} at route {r['route']}" + (" with route work under way" if r["route_work"] else "") + (", with no token" if token is None else "")
    if tuple(token[k] for k in ("task", "start", "definition", "address")) != tuple(state.get(k) for k in ("task", "start", "definition", "address")):
        return "the token does not name the bound process"
    if (token["epoch"], token["gen"]) != (state.get("epoch"), r["route_gen"]):
        return "the token is of another epoch or generation than the owner's"
    return None


def wake_page(get=None):
    """Why GET /_wake/page through the bound distribution's own domain does not answer 200 (production's:
    app.testrobin.ai; a rehearsal's: its throwaway's, v .6); None when it does."""
    import urllib.error
    import urllib.request

    def status(url):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=20) as answer:
                return answer.status
        except urllib.error.HTTPError as error:
            return error.code
        except OSError:
            return None
    bounded()
    page = profile().wake_page
    got = (get or status)(page)
    return None if got == 200 else f"{page} answered {got}, not 200"


def door_problem():
    """Why the task's security group does not hold exactly the origin door for 8443 (setup_origin_door's rule)."""
    served = origin_.served_
    bounded()
    group = served.group_id()
    bounded()
    prefix = served.prefix_list()
    bounded()
    rules = served.inbound(group)
    return None if len(rules) == 1 and served.is_door(rules[0], prefix) else "the task's security group does not hold exactly the origin door for 8443"


def preflight_origin(distribution, check=None, get=None, world=None):
    """--to-origin's preflight (section 6), in its order; Refused with the first reason. Returns the validated token."""
    def owner_and_name():
        _, state = owner_state()
        why = token_problem(state)
        token = (state or {}).get("prepared") if not why else None
        why = why or name_current(token["name"], token["address"], world)
        if why:
            raise Refused(f"the edge does not move to the origin: {why}; nothing was changed")
        return token
    token = owner_and_name()
    seen = {}
    (check or origin_.served_.check)(seen=seen, guard=bounded)   # FRESH: its rule for this machine made and removed by it; every call of it bounded
    if (seen.get("task"), seen.get("address")) != (token["task"], token["address"]):
        raise Refused(f"the served-certificate check read the task {seen.get('task')} at {seen.get('address')}, not the token's; nothing was changed")
    for why in (door_problem(), wake_page(get)):
        if why:
            raise Refused(f"the edge does not move to the origin: {why}; nothing was changed")
    bounded()
    status, _, config = dist_read(distribution)
    origin, behaviour, others = edge_check.found(config)
    trace = profile().rehearsal is None and edge_check.load().get("open")    # edge-check's trace is production's (v .6)
    if dist_shape(config) != "alb" or status != "Deployed" or origin or behaviour or others or trace:
        raise Refused("the distribution is not exactly the alb shape, Deployed, with no trace of edge-check; nothing was changed")
    again = owner_and_name()                                # right before the CloudFront attempt is authorized
    if again != token:
        raise Refused("the owner's token changed during the preflight; run it again")
    return token


class Production:
    """The production binding's view of its distribution, as merged in #649: edge_check's read (the alias) and
    edge_shapes' classification (setup-edge.py's managed shape)."""
    rehearsal, wake_page = None, WAKE_PAGE

    def read(self, distribution):
        return edge_check.read(distribution)

    def classify(self, config):
        return shapes.classify(config)


class Rehearsal:
    """A rehearsal binding's view of its throwaway (v .6, sections 12.1 and 12.2): only the recorded distribution, read
    as the recorded throwaway, classified by its exact profile."""

    def __init__(self, profile):
        self.profile, self.rehearsal, self.wake_page = profile, profile.run, profile.wake_page

    def read(self, distribution):
        if distribution != self.profile.distribution:
            raise Refused(f"the rehearsal is bound to {self.profile.distribution}, not {distribution}; nothing was read or changed")
        answer = aws_.asked("the distribution", "cloudfront", "get-distribution", "--id", distribution)
        try:
            return self.profile.read(answer)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Refused(f"{distribution} did not read as the recorded throwaway (its id, ARN, domain, no alternate name, the run's reference "
                          "and comment) with its status, ETag and configuration") from None

    def classify(self, config):
        return self.profile.classify(config)


PROFILE = {"now": Production()}            # the binding's view; set by binding(), production's until then


def profile():
    return PROFILE["now"]


def dist_read(distribution):
    """(status, ETag, configuration) of the bound distribution, read as the binding's profile reads it."""
    return profile().read(distribution)


def dist_shape(config):
    """alb, origin or other, by the binding's profile."""
    return profile().classify(config)


def binding(identify=None, rehearsal=False):
    """This run's binding (design v3, section 3): the account as STS names it, the region, the table, the distribution
    that carries app.testrobin.ai (edge_check.find) and this machine. Every resume compares the whole of it.
    rehearsal (v .6, section 12.2): the distribution is the fixture record's throwaway, never typed, of this account,
    region and machine, and never the one that carries app.testrobin.ai, read in the same binding; the binding adds
    the run and the profile's digest. It sets the view every read and classification of this run goes through."""
    bounded()
    account = aws_.asked("the account", "sts", "get-caller-identity").get("Account")
    if not (isinstance(account, str) and re.fullmatch(r"\d{12}", account)):
        raise Refused("the account could not be read as one; nothing was changed")
    bound = {"account": account, "region": REGION, "table": TABLE, "distribution": edge_check.find(), "machine": (identify or machine)()}
    if not rehearsal:
        PROFILE["now"] = Production()
        return bound
    try:
        state = rehearsal_.record()
        why = rehearsal_.unusable(state, account, REGION, bound["machine"])
        if why:
            raise rehearsal_.Unbound(why)
        view = Rehearsal(rehearsal_.Profile(state, shapes))
    except rehearsal_.Unbound as unbound:
        raise Refused(f"no rehearsal can be bound: {unbound}; nothing was changed") from None
    if view.profile.distribution == bound["distribution"]:
        raise Refused(f"the fixture's record names {bound['distribution']}, the distribution that carries app.testrobin.ai: never a rehearsal's; nothing was changed")
    PROFILE["now"] = view
    return dict(bound, distribution=view.profile.distribution, rehearsal=view.profile.run, profile=view.profile.digest)


# --- the owner's decisions the return reads (contract section 8, step 4; section 6's witness) ----------------------

def leave_decision(state, leave, gen, epoch):
    """What the owner made of the leave L (issued at generation `gen` of `epoch`), read from its state alone:
    "quiet" (seen at a genuinely quiet alb: nothing to move), "latched" (route leaving naming {L, gen + 1, epoch}),
    "halted" (a definitive halt under ITS leaving: --retry is the way on), "unknown" (under its leaving and halted
    without a halt: an operation's outcome is unknown, no retry), or "neither" (not read yet). Never inferred."""
    owner = commands.lifecycle_modules()[1]
    try:
        r = owner.route_state(state)
    except owner.Unreadable:
        return "neither"
    leaving, ours = r["leaving"], (leave, gen + 1, epoch)
    if (r["route"] == "leaving" and isinstance(leaving, dict) and (leaving.get("seq"), leaving.get("gen"), leaving.get("epoch")) == ours):
        if state.get("phase") == "halted":
            return "halted" if r["halt"] else "unknown"
        return "latched"
    quiet = (state.get("phase") == "awake" and r["route"] == "alb" and r["route_work"] is None and not state.get("goal")
             and not state.get("open") and not state.get("carried") and leaving is None)
    if quiet and r["leave_seen"] >= leave and (r["route_gen"], state.get("epoch")) == (gen, epoch):
        return "quiet"
    return "neither"


def witness_problem(state, leave):
    """Why the owner's witness of the leave L is not CURRENT (section 6): route leaving, `left` naming L at the route's
    generation and the owner's epoch, for the bound task, start, definition and address. None when it is; the name's
    currency (name_current on its name and address) is read apart, by the caller."""
    owner = commands.lifecycle_modules()[1]
    try:
        r = owner.route_state(state)
    except owner.Unreadable as bad:
        return f"the owner's route is not of its form ({bad})"
    left = r["left"]
    if r["route"] != "leaving" or not left:
        return f"no witness: the route is {r['route']}"
    if (left["seq"], left["gen"], left["epoch"]) != (leave, r["route_gen"], state.get("epoch")):
        return f"the witness names the leave {left['seq']} of generation {left['gen']}, not {leave} of {r['route_gen']}"
    if tuple(left[k] for k in ("task", "start", "definition", "address")) != tuple(state.get(k) for k in ("task", "start", "definition", "address")):
        return "the witness names another process than the bound one"
    return None


def route_status(out=say, world=None, rehearsal=False):
    """--route-status (section 10): reads only. Each part that cannot be read is said UNREADABLE, never absent; 1 then,
    else 0. The token's name evidence is said as HISTORICAL; the name's current reading is its own line. With
    --rehearsal (v .6) the distribution is the bound throwaway; the inhibitor is said either way."""
    failed = False
    try:
        item = inhibitor()
        out("inhibitor: " + ("none (edge#inhibit does not exist)" if item is None else
                             f"SET by the rehearsal of run {item['run']} (operation {item['operation']}, since {item.get('set_at')}): every make sleep is refused"
                             if item["inhibit"] else f"clear (last set by run {item['run']}; cleared by {item.get('cleared_by')} at {item.get('cleared_at')})"))
    except (Unreadable, Refused) as bad:
        failed = True
        out(f"inhibitor: UNREADABLE ({bad})")
    try:
        version, item = coordinator()
        if item is None:
            out("coordinator: none (edge#route does not exist)")
        else:
            groups = groups_of(item["groups"])
            out(f"coordinator: operation {item['id']} ({item['direction']}), phase {item['phase']}, version {version}, machine ...{item['bound']['machine'][-8:]}")
            out("  handoffs: " + ("; ".join(f"{h.get('kind')} {h.get('seq')} (generation {h.get('gen')})" for h in item["handoffs"] if isinstance(h, dict)) or "none"))
            out(f"  request groups: {len(groups)}; open: {', '.join(str(g['etag']) for g in groups if not settled_group(g)) or 'none'}")
    except (Unreadable, Refused) as bad:
        failed = True
        out(f"coordinator: UNREADABLE ({bad})")
    try:
        distribution = binding(rehearsal=True)["distribution"] if rehearsal else edge_check.find()
        status, etag, config = dist_read(distribution) if rehearsal else edge_check.read(distribution)
        out(f"distribution: {distribution}" + (f" (the rehearsal's throwaway, run {profile().rehearsal})" if rehearsal else "")
            + f", shape {dist_shape(config) if rehearsal else shapes.classify(config)}, {status}, ETag {etag}")
    except (Unreadable, Refused) as bad:
        failed = True
        out(f"distribution: UNREADABLE ({bad})")
    owner = commands.lifecycle_modules()[1]
    try:
        _, state = owner_state()
        if state is None:
            out("owner: not active")
        else:
            r = owner.route_state(state)
            token, left, done, halt, leaving = r["prepared"], r["left"], r["back_done"], r["halt"], r["leaving"]
            out(f"owner: phase {state.get('phase')}, route {r['route']} (generation {r['route_gen']}), route work {r['route_work'] or 'none'}; "
                f"bound task ...{str(state.get('task'))[-8:]} at {state.get('address')}")
            out("token: " + (f"direct {token['seq']} (generation {token['gen']}) for task ...{token['task'][-8:]} at {token['address']}; its name evidence is "
                             f"HISTORICAL (revision {token['name']['revision']}, change {token['name']['id']}), not a reading of the name now" if token else "none"))
            out("leaving: " + (f"the leave {leaving['seq']} (generation {leaving['gen']}), last retry taken {leaving['retry']}" if leaving else "none")
                + f"; retry_seen {r['retry_seen']}")
            out("witness: " + (f"the leave {left['seq']}: " + (witness_problem(state, left["seq"]) or "current for the bound process") if left else "none"))
            out("back done: " + (f"the back {done['seq']} (generation {done['gen']}): history, not a reading that the app is up" if done else "none"))
            out("halt: " + (f"{halt['kind']}" + (f" (count {halt['count']})" if "count" in halt else "") + f" of {halt['op']}, after the retry {halt['after']}" if halt else "none"))
    except (Unreadable, Refused, owner.Unreadable) as bad:      # the owner's own reading refuses a malformed state: said, never a crash
        failed = True
        out(f"owner: UNREADABLE ({bad})")
    try:
        env = world or origin_.World()
        _, journal = env.load()
        published = (journal or {}).get("published") or {}
        out(f"the name now: published revision {published.get('rev')} at {published.get('address')}" + ("; a change is OPEN" if (journal or {}).get("open") else ""))
    except (Unreadable, Refused) as bad:
        failed = True
        out(f"the name now: UNREADABLE ({bad})")
    return 1 if failed else 0


def release(ident, bound, now):
    """--release: only a held path's record, and only when every request group of it is settled (closed)."""
    op = resume(ident, bound)
    if op.item["phase"] != "held":
        raise Busy(f"operation {ident} is {op.item['phase']}, not a held path's: --release does not end it")
    open_ = [g.get("etag") for g in groups_of(op.item["groups"]) if not settled_group(g)]
    if open_:
        raise Busy(f"operation {ident} holds request groups that are not settled (ETag {', '.join(map(str, open_))}): it stays held")
    return change(op, "released", now, ("held",))


# --- the inhibitor (contract v .6, section 12.3) --------------------------------------------------------------------
# edge#inhibit keeps every sleep out while the owner's direct may describe a rehearsal's throwaway: SET inside every
# rehearsal's acquisition, CLEARED only inside a rehearsal --to-alb's done at a verified quiet alb, read together with
# edge#route as one snapshot, and fenced in every make sleep (lifecycle/commands.py). The owner never reads it.
PAIRED = ("acquisition", "done and clear")


def inhibit_form(item):
    """Why edge#inhibit as read is not of this tool's form; None when it is. The rule itself is make sleep's too and
    lives in ONE place, lifecycle/commands.py (v .7, section 12.7)."""
    return commands.inhibit_form(item)


def inhibitor():
    """edge#inhibit as read (consistent), or None when DynamoDB says it does not exist. One that cannot be read, or of
    another form, is unreadable: never taken for absent or clear."""
    item = _item(INHIBIT)
    why = item is not None and inhibit_form(item)
    if why:
        raise Unreadable(f"edge#inhibit is not of this tool's form ({why}); nothing was concluded")
    return item


def joint():
    """((version, item) of edge#route, (version, item) of edge#inhibit) from ONE TransactGetItems, an atomic snapshot of
    both. An incomplete or failed read is unreadable, never an absent item."""
    bounded()
    keys = [{"Get": {"TableName": TABLE, "Key": {"pk": {"S": pk}}}} for pk in (KEY, INHIBIT)]
    rc, out, err = aws_.aws("dynamodb", "transact-get-items", "--region", REGION, "--transact-items", json.dumps(keys), "--output", "json")
    if rc != 0:
        raise Unreadable(f"edge#route and edge#inhibit could not be read together ({aws_.first_line(err)}); nothing was concluded")
    try:
        responses = json.loads(out)["Responses"]
        if not (isinstance(responses, list) and len(responses) == 2 and all(r is None or isinstance(r, dict) for r in responses)):
            raise ValueError
        items = [{k: rec.plain(v) for k, v in r["Item"].items()} if r and "Item" in r else None for r in responses]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Unreadable("edge#route and edge#inhibit did not answer as two items in order; nothing was concluded") from None
    route_item, inhibit_item = items
    why = (route_item is not None and form(route_item)) or (inhibit_item is not None and inhibit_form(inhibit_item))
    if why:
        raise Unreadable(f"edge#route or edge#inhibit is not of this tool's form ({why}); nothing was concluded")
    return (route_item["version"] if route_item else 0, route_item), (inhibit_item["version"] if inhibit_item else 0, inhibit_item)


def _update(pk, sets, condition, names, values):
    """One Update of a transaction: SET every member of `sets`, each through an expression attribute name."""
    return {"Update": {"TableName": TABLE, "Key": {"pk": {"S": pk}}, "UpdateExpression": "SET " + ", ".join(f"#{k} = :{k}" for k in sets),
                       "ConditionExpression": condition, "ExpressionAttributeNames": dict(names, **{f"#{k}": k for k in sets}),
                       "ExpressionAttributeValues": dict({k: rec.typed(v) for k, v in values.items()}, **{f":{k}": rec.typed(v) for k, v in sets.items()})}}


def paired(record, what, items, versions):
    """A coordinator transition paired with the inhibitor's: ONE TransactWriteItems, a NEW durable file in the
    operation's folder before its first send, never rebuilt (section 12.3); settled by settle_paired."""
    mark, stem = items[0]["Update"]["ExpressionAttributeValues"][":w"]["S"], what.replace(" ", "-")
    taken = [int(m.group(1)) for line in record.lines() if line.get("what") == f"{what} attempt" and (m := re.search(r"-(\d+)\.json$", str(line.get("path"))))]
    path = publish(STATE / record.ident / f"{stem}-{next_number(STATE / record.ident, stem, taken, first=0)}.json", json.dumps(items).encode())
    record.add(what=f"{what} attempt", path=str(path), mark=mark, versions=list(versions))
    return settle_paired(record, what, path, mark, versions)


def settle_paired(record, what, path, mark, versions, lost=False, read_first=False):
    """The outcome of a paired transition, positive evidence first (section 12.3): "ok" when a mark of ours is read on
    EITHER item (the whole transaction applied, even if the other item was superseded since); the SAME frozen
    transaction again while both items are at the versions it is conditioned on; "conflict" when it was cancelled at
    those versions with nothing lost before (nothing of it applied); "superseded" when a version moved and no mark of
    ours is left (it can no longer apply; its outcome unconfirmed, never called "never applied"). Unreadable while it
    stays unresolved. After a lost answer a cancellation or a refusal is that attempt's own result only."""
    for _ in range(TRIES):
        if not read_first:
            outcome, detail = sent(path, 2)
            record.add(what=f"{what} outcome", outcome=outcome, detail=detail, mark=mark)
            if outcome == "committed":
                record.add(what=what, outcome="ok", mark=mark)
                return "ok"
            if outcome == "refused" and not lost:
                record.add(what=what, outcome="refused", mark=mark, detail=detail)
                raise Refused(f"DynamoDB refused the {what} ({detail}); nothing of it was applied")
            lost = lost or outcome != "cancelled"
        read_first = False
        with settling():                         # the reads that settle it: past the bound too
            (rv, ritem), (iv, iitem) = joint()
        if mark in ((ritem or {}).get("w"), (iitem or {}).get("w")):
            record.add(what=what, outcome="ok", mark=mark, settled_by="its mark read back")
            return "ok"
        if [rv, iv] != list(versions):
            record.add(what=what, outcome="superseded" if lost else "conflict", mark=mark, versions_now=[rv, iv])
            return "superseded" if lost else "conflict"
        if not lost and "ConditionalCheckFailed" in detail:
            record.add(what=what, outcome="conflict", mark=mark, detail=detail)
            return "conflict"
    record.add(what=what, outcome="unresolved", mark=mark)
    raise Unreadable(f"the {what} stays without a known outcome; the record {record.path} holds it: run the same command again")


def unresolved(record, what):
    """The last frozen attempt of `what` in the record when no settled outcome follows it, or None."""
    lines = record.lines()
    attempts = [line for line in lines if line.get("what") == f"{what} attempt"]
    if not attempts:
        return None
    last_ = attempts[-1]
    done = any(line.get("what") == what and line.get("mark") == last_.get("mark") and line.get("outcome") in ("ok", "conflict", "superseded", "refused")
               for line in lines)
    return None if done else last_


def reconcile():
    """Every rehearsal record of this machine with a paired write whose outcome is not settled, settled first (section
    12.3): its marks read before anything is sent, then the SAME frozen transaction while it can still
    apply, else superseded. A new acquisition is formed only after an old one is positively excluded from applying.
    Returns [(operation, what, outcome)]."""
    found = []
    for path in sorted(STATE.glob("*.jsonl")) if STATE.is_dir() else []:
        if not ID.fullmatch(path.stem):
            continue
        record = Record(path.stem)
        bound = record.bound()
        if not (isinstance(bound, dict) and "rehearsal" in bound):
            continue
        for what in PAIRED:
            pending = unresolved(record, what)
            if pending:
                found.append((record.ident, what, settle_paired(record, what, Path(pending["path"]), pending["mark"], pending["versions"], lost=True, read_first=True)))
    return found


def acquire_inhibiting(direction, bound, by, now):
    """A rehearsal's acquisition and the inhibitor's SET in ONE transaction (section 12.3): edge#route absent or terminal
    at the version read; edge#inhibit absent, or at the version read and clear or this run's."""
    reconcile()
    (version, item), (iv, inhibit) = joint()
    if item is not None and item["phase"] not in TERMINAL:
        raise Busy(f"edge#route is held by operation {item['id']} ({item['phase']}, {item['direction']}); nothing was changed")
    if inhibit is not None and inhibit["inhibit"] and inhibit["run"] != bound["rehearsal"]:
        raise Refused(f"sleeps are inhibited by the rehearsal of run {inhibit['run']} (operation {inhibit['operation']}): the rehearsal of run "
                      f"{bound['rehearsal']} does not begin before its --to-alb --rehearsal clears it; nothing was changed")
    record = Record(uuid.uuid4().hex)
    record.add(what="acquire", bound=bound, direction=direction, version=version, by=by, inhibitor_version=iv)      # the first line binds
    mark = uuid.uuid4().hex
    sets = {"version": version + 1, "id": record.ident, "phase": "claimed", "direction": direction, "handoffs": [], "groups": [],
            "at": now, "by": by, "bound": bound, "w": mark}
    if item is None:
        route_part = _update(KEY, sets, "attribute_not_exists(#pk)", {"#pk": "pk"}, {})
    else:
        route_part = _update(KEY, sets, "#phase IN (:c_t0, :c_t1, :c_t2) AND #version = :c_v", {},
                             {":c_v": version, **{f":c_t{i}": p for i, p in enumerate(TERMINAL)}})
    isets = {"inhibit": True, "run": bound["rehearsal"], "operation": record.ident, "version": iv + 1, "w": mark, "set_at": now, "set_by": by}
    if inhibit is None:
        inhibit_part = _update(INHIBIT, isets, "attribute_not_exists(#pk)", {"#pk": "pk"}, {})
    else:
        inhibit_part = _update(INHIBIT, isets, "#version = :c_v AND (#inhibit = :c_f OR #run = :c_r)", {}, {":c_v": iv, ":c_f": False, ":c_r": bound["rehearsal"]})
    outcome = paired(record, "acquisition", [route_part, inhibit_part], (version, iv))
    if outcome != "ok":
        raise Busy(f"edge#route or edge#inhibit moved before this acquisition ({outcome}); nothing more was changed: read --route-status --rehearsal")
    return Operation(record, version + 1, dict(sets))


def done_clearing(op, now, allowed, quiet):
    """A rehearsal --to-alb's terminal done (section 12.3), with the inhibitor's CLEAR in the same transaction when
    quiet() (a fresh reading of the owner's rule 4 quiet alb) holds; otherwise its plain done, and the inhibitor stays
    set. While this operation holds the coordinator no commit can be delivered, so the owner cannot reach direct between
    that reading and the transaction. An unsettled earlier attempt of it is settled first. True when it cleared."""
    pending = unresolved(op.record, "done and clear")
    if pending and settle_paired(op.record, "done and clear", Path(pending["path"]), pending["mark"], pending["versions"], lost=True, read_first=True) == "ok":
        op.version, op.item = op.version + 1, dict(op.item, phase="done")
        return True
    bound = op.item["bound"]
    (rv, ritem), (iv, inhibit) = joint()
    if ritem is None or ritem["id"] != op.ident or rv != op.version:
        raise Unreadable(f"edge#route is not operation {op.ident} at its version {op.version}: nothing was written; read --route-status --rehearsal")
    if not (inhibit and inhibit["inhibit"] and inhibit["run"] == bound["rehearsal"] and inhibit["operation"] == op.ident):
        raise Unreadable(f"edge#inhibit is not set by operation {op.ident} while it holds the coordinator: nothing was written; read --route-status --rehearsal")
    if not quiet():
        change(op, "done", now, allowed)
        return False
    mark = uuid.uuid4().hex
    sets = {"version": op.version + 1, "phase": "done", "at": now, "w": mark}
    route_part = _update(KEY, sets, "#id = :c_id AND #version = :c_v AND #phase IN (" + ", ".join(f":c_p{i}" for i in range(len(allowed))) + ")",
                         {"#id": "id"}, {":c_id": op.ident, ":c_v": op.version, **{f":c_p{i}": p for i, p in enumerate(allowed)}})
    isets = {"inhibit": False, "version": iv + 1, "w": mark, "cleared_at": now, "cleared_by": op.ident}
    inhibit_part = _update(INHIBIT, isets, "#version = :c_v AND #inhibit = :c_t AND #run = :c_r AND #operation = :c_id", {"#run": "run", "#operation": "operation"},
                           {":c_v": iv, ":c_t": True, ":c_r": bound["rehearsal"], ":c_id": op.ident})
    outcome = paired(op.record, "done and clear", [route_part, inhibit_part], (rv, iv))
    if outcome != "ok":
        raise Unreadable(f"the done of operation {op.ident} with the inhibitor's clear came out {outcome}, while only it writes either item: read --route-status --rehearsal")
    op.version, op.item = op.version + 1, dict(op.item, **sets)
    return True


_WORLD = []


def owner_world():
    """The owner's own reading of what is wanted (lifecycle/owner_world.py's wanted_of), loaded once."""
    if not _WORLD:
        _WORLD.append(_load("owner_world_for_edge_route", HERE / "lifecycle" / "owner_world.py"))
    return _WORLD[0]


def unseen_sleep(state, now):
    """(why, seq): why a rehearsal's D must wait (section 12.3, the order): a sleep the owner has not seen yet is wanted,
    by the owner's own reading of intent#live (wanted_of); None when none is (at alb the owner refuses it at its next
    step). And the intent#live sequence of THAT SAME read: the direct is sent only in a transaction conditioned on it
    (section 12.7, v .7), so an intent that lands after this reading cancels the direct instead of being overwritten."""
    live = _item(commands.LIVE_ITEM) or {}
    seq = live.get("seq", 0) if "seq" in live else 0
    if not _whole(seq):
        raise Unreadable("intent#live holds a sequence of another shape; nothing was sent")
    try:
        want = owner_world().wanted_of(live, now, Unreadable)
    except Unreadable as bad:
        raise Unreadable(f"what is wanted could not be read ({bad}); nothing was sent") from None
    seen = int(state.get("sleep_seen") or 0)
    why = None if int(want["sleep"]) <= seen else f"the sleep intent {want['sleep']} is not seen by the owner yet (its sleep_seen is {seen}): at alb it refuses it at its next step"
    return why, seq
