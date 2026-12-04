"""REQ-594 clause 6, step 6 part 2 (the step 6 plan, section 3): make origin, the bootstrap
command of the origin name's mover.

make origin ARGS=--status reads; ARGS=--live makes origin.app.testrobin.ai point at the service's one running task;
ARGS=--park takes the address away again; ARGS="--receipt FILE" hands in a receipt an earlier run could not write.
It is for the controlled check before the cutover (the plan's part 3) and for nothing after it: once the lifecycle
owner is active (the journal says so) it changes nothing.

The rules are the mover's (deploy/aws/lifecycle/origin_mover.py); this file only gives it the real world:
- The journal is one attribute, origin_journal, of the lifecycle's state item (table testrobin-lifecycle, pk app), with
  its version in origin_version. It is written by an update of those two attributes alone, under a condition on the
  version read, so the dry run's own attributes on that item are never touched. One attempt; a failed condition is a
  conflict; any other failure is "not known".
- Route 53 gets exactly one request per change (one attempt). "refused" is said only for Route 53's own answer to that
  request with a code that means nothing was applied (REFUSED, below). A time-out, an answer that cannot be read and
  every other failure are "not known".
- --live first reads the service's one running task and its public address, runs the served-certificate check
  (make setup-cert ARGS=--check-served: the certificate, the name, the 403 without the origin header), and goes on only
  when that check was made against the very task and address read here. Before every step that could send the
  change, task and address are read again; a difference stops it. This is an observation, not a lock: a task that
  restarts later leaves the name pointing at nothing, which the check in part 3 would show and stop on.
- A receipt the mover hands back because the journal could not take it is held until the mover says it is recorded,
  or void (a never-sent receipt whose claim can no longer be written), and handed in again; if the run ends with it unsaved it is written whole to a file under ~/.testrobin/ and the
  command says how to hand it in; if that file cannot be written, the whole receipt is printed.
- Once the owner is active, every reading a changing run makes refuses, not only the first.
Standard library only; it calls the aws command and dig, for which the tests put stand-ins.
"""
import datetime
import importlib.util
import json
import os
import secrets
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mover = _load("origin_mover", HERE / "lifecycle" / "origin_mover.py")
name_ = _load("setup_origin_name", HERE / "setup_origin_name.py")     # zone_id, at_name, name_servers, dig, MARK, NAME
served_ = _load("check_served_cert", HERE / "check_served_cert.py")   # task_address, check
aws_, Refused, Unreadable = name_.aws_, name_.Refused, mover.Unreadable
TABLE, KEY = "testrobin-lifecycle", '{"pk": {"S": "app"}}'
REFUSED = ("InvalidChangeBatch", "InvalidInput", "NoSuchHostedZone", "AccessDenied", "PriorRequestNotComplete")
BUDGET, PAUSE = 300.0, 5.0                          # the time in which a run starts a new step (see run), and the wait between looks
RECEIPTS = Path.home() / ".testrobin"
USAGE = 'usage: origin.py --status | --live | --park | --receipt FILE   (make origin ARGS=...)'


def say(text):
    print(text, flush=True)


def once(*args):
    """One aws call as exactly one request: (exit status, out, err). The CLI's own retries are off for this call.
    It goes through aws_.aws like every read of this command, so that ONE function is every way this file reaches
    AWS: a test that replaces that function has replaced all of them (on 2026-12-01 a path of its own for changes,
    in another tool, let ten real requests through an older stand-in). This file starts no process itself."""
    kept = {key: os.environ.get(key) for key in ("AWS_MAX_ATTEMPTS", "AWS_RETRY_MODE")}
    os.environ.update(AWS_MAX_ATTEMPTS="1", AWS_RETRY_MODE="standard")
    try:
        return aws_.aws(*args, "--output", "json")
    finally:
        for key, value in kept.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def read(what, call):
    try:
        return call()
    except Refused as refused:
        raise Unreadable(f"{what}: {refused}") from None


class World:
    """The mover's env, on the aws command and dig."""
    name = name_.NAME

    def __init__(self, changing=False):
        self.zone, self.changing = read("the zone", name_.zone_id), changing
        self.deadline = None                          # set by run(): after it no request to Route 53 is launched

    def load(self):
        rc, out, err = aws_.aws("dynamodb", "get-item", "--table-name", TABLE, "--key", KEY, "--consistent-read", "--output", "json")
        if rc != 0:
            raise Unreadable(f"the lifecycle's state item could not be read ({aws_.first_line(err)})")
        try:                                          # the CLI prints nothing at all for an item that does not exist (read live)
            item = json.loads(out).get("Item") if out.strip() else {}
        except (ValueError, AttributeError):
            item = None
        if not isinstance(item, dict):
            raise Unreadable("the lifecycle's state item did not read as an item")
        version, journal = item.get("origin_version"), item.get("origin_journal")
        if version is None and journal is None:
            return None, None
        try:
            found = int(version["N"]), json.loads(journal["S"])
        except (KeyError, TypeError, ValueError):
            found = None
        if not found or found[0] < 1 or not isinstance(found[1], dict):
            raise Unreadable("the journal's attributes on the state item do not read as a version and a value")
        if self.changing and found[1].get("active") is not None:
            # Every reading a changing run makes says this again: the owner's activation raises the version, so a write
            # from a reading before it loses its condition, and a reading after it stops here.
            raise Unreadable("the lifecycle owner is active: it alone changes the origin name; this command only reads (--status)")
        return found

    def save(self, version, journal):
        if journal.get("active") is not None:
            return "conflict"                         # this command never writes a journal the owner has taken
        values = {":j": {"S": json.dumps(journal, sort_keys=True)}, ":n": {"N": str((version or 0) + 1)}}
        condition = "attribute_not_exists(origin_version) AND attribute_not_exists(origin_journal)"
        if version is not None:
            values[":v"], condition = {"N": str(version)}, "origin_version = :v"
        rc, _, err = once("dynamodb", "update-item", "--table-name", TABLE, "--key", KEY, "--update-expression",
                          "SET origin_journal = :j, origin_version = :n", "--condition-expression", condition,
                          "--expression-attribute-values", json.dumps(values))
        if rc == 0:
            return "ok"
        return "conflict" if aws_.code_of(err, "UpdateItem") == "ConditionalCheckFailedException" else "unknown"

    def listing(self):
        return read("the name's record sets", lambda: name_.at_name(self.zone))

    def servers(self):
        return [{"TXT": name_.dig(server, kind="TXT"), "A": name_.dig(server, kind="A")}
                for server in read("the zone's name servers", lambda: name_.name_servers(self.zone))]

    def send(self, batch):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return "unsent", "the run's time for starting a change was over before the request; it was not launched"
        rc, out, err = once("route53", "change-resource-record-sets", "--hosted-zone-id", self.zone, "--change-batch", json.dumps(batch))
        if rc == 0:
            try:
                change = json.loads(out)["ChangeInfo"]["Id"]
            except (ValueError, KeyError, TypeError):
                change = None
            if isinstance(change, str) and name_.CHANGE_ID.fullmatch(change):
                return "accepted", change
            return "unknown", "an answer without a change id"
        code = aws_.code_of(err, "ChangeResourceRecordSets")
        return ("refused", code) if code in REFUSED else ("unknown", code or aws_.first_line(err))

    def change_status(self, change):
        rc, out, _ = aws_.aws("route53", "get-change", "--id", change, "--output", "json")
        try:
            status = json.loads(out)["ChangeInfo"]["Status"] if rc == 0 else None
        except (ValueError, KeyError, TypeError):
            status = None
        return status if status in ("INSYNC", "PENDING") else None

    def mark_read(self):
        rc, out, err = aws_.aws("ssm", "get-parameter", "--name", name_.MARK, "--output", "json")
        if rc != 0:
            if aws_.code_of(err, "GetParameter") == "ParameterNotFound":
                return None
            raise Unreadable(f"the hand-over mark could not be read ({aws_.first_line(err)})")
        try:
            value = json.loads(out)["Parameter"]["Value"]
        except (ValueError, KeyError, TypeError):
            value = None
        if not isinstance(value, str) or not value:
            raise Unreadable("the hand-over mark did not read as a value")
        return value

    def mark_create(self, value):
        rc, _, err = once("ssm", "put-parameter", "--name", name_.MARK, "--type", "String", "--no-overwrite", "--value", value,
                          "--description", "REQ-594: the origin name is handed over to the mover with this journal identity")
        if rc == 0:
            return "created"
        return "exists" if aws_.code_of(err, "PutParameter") == "ParameterAlreadyExists" else "unknown"

    def new_id(self):
        return secrets.token_hex(16)

    def now(self):
        return f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}"


def task():
    """(task arn, public address) of the service's one running task."""
    account = aws_.asked("the account", "sts", "get-caller-identity").get("Account")
    return served_.task_address(account)


def proved():
    """The task and address the served-certificate check was made against, which must be the ones read here first."""
    first, seen = task(), {}
    say(f"the service's task {first[0].rsplit('/', 1)[1]} at {first[1]}; checking what it serves on 8443 (make setup-cert ARGS=--check-served)")
    if served_.check(seen=seen) != 0 or (seen.get("task"), seen.get("address")) != first:
        raise Refused("the served-certificate check was not made against the task and address read first; nothing was changed")
    return first


def keep_receipt(receipt):
    """Keep a receipt in a file, written whole or not at all; the path. A file that cannot be written must not cost the
    receipt: it is then printed whole, and the caller says that it was not saved."""
    text = json.dumps(receipt, sort_keys=True)
    path = RECEIPTS / f"origin-receipt-{receipt['claim']}.json"
    try:
        RECEIPTS.mkdir(mode=0o700, exist_ok=True)
        part = path.with_suffix(f".{os.getpid()}.part")
        part.write_text(text + "\n")
        os.replace(part, path)
    except OSError as failed:
        say(f"A RECEIPT IS NOT IN THE JOURNAL AND COULD NOT BE SAVED TO A FILE ({type(failed).__name__}: {failed}). Keep this line; it is the "
            f"whole receipt. Put it into a file and hand it in with make origin ARGS=\"--receipt FILE\". Until then no change is sent:\n{text}")
        return None
    say(f"A RECEIPT IS NOT IN THE JOURNAL. It is kept in {path}; hand it in with: make origin ARGS=\"--receipt {path}\". "
        f"Until then no change is sent. The receipt: {text}")
    return path


def run(env, want, receipt=None, bound=None):
    """Call the mover step by step until the wanted state is confirmed or something stops it. BUDGET is the time in
    which a new step may be started and in which the request to Route 53 may be launched: it is asked before every step
    and again right before the request (a request that would start after it is not launched, and the mover closes its
    claim as never sent). Readings that run are not cut short, so a run can end later than that. After it nothing new
    is started except one more try to hand in a receipt that is held.
    `bound` is the (task, address) --live proved: it is read again before EVERY step towards the wanted state, whatever
    the step before answered, because any of them can be the one that sends. A hand-in of
    a receipt needs no such proof: it records what already happened. A receipt is held until the mover says "recorded"
    or "void". A run that was started for a receipt alone (no wanted state) ends with 0 as soon as that receipt is void:
    it is settled without a change, and what else is open was not asked. After "recorded" such a run looks at the
    change the receipt belongs to, as before."""
    end, held = time.monotonic() + BUDGET, receipt
    env.deadline = end
    try:
        while True:
            over = time.monotonic() >= end
            if over and held is None:
                say(f"NOT CONFIRMED: the {BUDGET:.0f} s in which this run starts a new step are over (it is {time.monotonic() - end + BUDGET:.0f} s "
                    "after its start); nothing further is started and nothing was sent a second time. Run make origin ARGS=--status, then the same command again")
                return 1
            if held is None and bound is not None and task() != bound:
                raise Refused("the service's task or its address changed since the check; nothing further is sent")
            answer = mover.step(env, None if held is not None else want, receipt=held)
            state = answer["state"]
            say(f"  {state}: {answer['text']}")
            if state in ("recorded", "void"):                           # only a hand-in is answered so. The receipt is settled: in the journal, or
                held = None                                             # void (its claim can no longer be written). That is the receipt's end,
                if state == "void" and want is None:                    # never the target's: a run for the receipt alone has done what it was
                    return 0                                            # started for, and nothing else that is open is its business
                continue                                                # every other run goes on with what it was started for
            if answer.get("receipt") is not None:
                held = answer["receipt"]
            if held is not None:
                if over or state == "stopped":
                    return 1
                time.sleep(PAUSE)
                continue
            if state == "done" or (want is None and state in ("settled", "idle")):
                return 0
            if state in ("unresolved", "drift", "stopped", "refused", "conflict", "store-unknown", "never-sent"):
                return 1
            if state in ("pending", "retry"):
                time.sleep(PAUSE)
    finally:
        if held is not None:
            try:
                keep_receipt(held)
            except OSError as failed:                 # whatever goes wrong with the file, the receipt itself is shown whole
                say(f"A RECEIPT IS NOT IN THE JOURNAL AND COULD NOT BE SAVED TO A FILE ({type(failed).__name__}: {failed}). Keep this line; it is "
                    f"the whole receipt, to be handed in with make origin ARGS=\"--receipt FILE\":\n{json.dumps(held, sort_keys=True)}")


def main(argv):
    if not argv or argv[0] not in ("--status", "--live", "--park", "--receipt") or len(argv) != (2 if argv[0] == "--receipt" else 1):
        print(USAGE, file=sys.stderr)
        return 1
    try:
        env = World(changing=argv[0] != "--status")
        if argv[0] == "--status":
            say("\n".join(mover.view(env)))
            return 0
        env.load()                                    # refuses at once when the owner is active; every later reading does too
        if argv[0] == "--receipt":
            receipt = json.loads(Path(argv[1]).read_text())
            if not isinstance(receipt, dict) or set(receipt) != {"claim", "outcome", "detail"} or receipt["outcome"] not in ("accepted", "unanswered", "refused"):
                raise Refused("the file does not hold a receipt")
            return run(env, None, receipt=receipt)
        if argv[0] == "--park":
            return run(env, ("parked", None))
        bound = proved()
        return run(env, ("live", bound[1]), bound=bound)
    except (Refused, Unreadable, OSError, ValueError) as stop:
        say(f"NOT DONE: {stop}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
