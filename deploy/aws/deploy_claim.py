"""REQ-594 step 6 part 4 (b), b2.4: the bootstrap deploy's claim on the lifecycle's state item. Its contract is
the step 6 adapter design, section 9, "The bootstrap deploy" (v .17 to .19).

deploy/aws/deploy-fargate.sh (make deploy-app) runs it under the repository's own Python (.venv/bin/python -I) with
boto3's clients of one attempt each. Each call ends 0 to go on, 1 refused, 2 PENDING, and says why:

  acquire STATE                      before the deploy's first change: the item read as ONE inactive item without a claim,
                                     the service read as the one ACTIVE service, then the claim (phase claimed) by one
                                     conditional write. STATE keeps the claim's exact text, written there before the write.
  record STATE DEFINITION IMAGE      after the registration: the definition read back (that ARN, that image by digest, one
                                     container without an entry point or command of its own, ADMISSION_AT_START=closed, not
                                     restartable), then the deploy's record with the claim (phase recorded), read back.
  send STATE SUBNETS SECURITY_GROUP  the claim marked sent with THIS invocation's own attempt and CONFIRMED (its success, or a
                                     read-back of this attempt's exact text; a mark that lost its condition never is), then ONE
                                     UpdateService of the existing service to the target on FARGATE, then the request's
                                     terminal answer written into the claim, then the settled-target proof within 15 minutes
                                     on a monotonic clock (each read begun only within them) and the release. A stop before
                                     the mark cancels this run's claim. From the sent mark on, nothing depends on STATE.
  cancel STATE                       the run's own end before anything was sent: its claim released when it reads claimed or
                                     recorded; a sent claim and another run's claim are never removed.
  recover                            make deploy-app ARGS=--settle: by what the claim on the item says.

Every write is ONE SDK attempt and is never sent again. Only the service's own failed condition says "not applied";
anything else is read back exactly, strongly consistently. Every continuation uses this run's claim's exact text, never a
newer claim read. Its only writes to the item are deploy_claim and deploy; it runs no make origin and writes neither the
owner's nor the mover's journal.
"""
import datetime
import importlib.util
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REGION = "us-east-2"
TABLE = "testrobin-lifecycle"
KEY = {"pk": {"S": "app"}}
CLUSTER = SERVICE = "testrobin"
CLAIM = "deploy_claim"
NAMES = {"#k": "pk", "#c": CLAIM, "#d": "deploy", "#o": "owner", "#ov": "owner_version"}
PHASES = ("claimed", "recorded", "sent")
KEYS = {"at", "attempt", "id", "outcome", "phase", "target"}
CONFLICT = "ConditionalCheckFailedException"
CAPACITY = "FARGATE"
SETTLE_SECONDS, POLL_SECONDS = 15 * 60.0, 15.0
ID = re.compile(r"[0-9a-f]{32}")
AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
SUBNET, GROUP = re.compile(r"subnet-[0-9a-f]+"), re.compile(r"sg-[0-9a-f]+")
SETTLE = "make deploy-app ARGS=--settle"
USAGE = ("usage: deploy_claim.py acquire STATE | record STATE DEFINITION IMAGE | send STATE SUBNETS SECURITY_GROUP | "
         "cancel STATE | recover")
_CLI = []


def cli():
    """owner_cli from this checkout: the lifecycle's modules, the world and the gate's proof are activation's own."""
    if not _CLI:
        spec = importlib.util.spec_from_file_location("owner_cli_of_deploy_claim", HERE / "owner_cli.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _CLI.append(module)
    return _CLI[0]


class Unreadable(Exception):
    """The item, or the claim on it, does not read as one; the text says what."""


class Unkept(Exception):
    """STATE could not be written or replaced: this run's claim is not kept in its file (the text says how)."""


class Stop(Exception):
    """The call ends with `code` (1 refused, 2 PENDING) and these words."""

    def __init__(self, code, words):
        super().__init__(words)
        self.code, self.words = code, words


def say(text):
    """One line of words, best effort for a broken or closed stream: such a failure (OSError, or ValueError when it is
    closed) never leaves this function; the line goes to stderr instead, or nowhere, and what the call does and how it
    ends do not change (a diagnostic that fails after the request was sent must not turn it into a
    refusal). Any other exception of a stream is not handled here: it takes main's unexpected-error path (PENDING)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            print(f"deploy claim: {text}", file=stream, flush=True)
            return
        except (OSError, ValueError):
            continue


def said(failed):
    return cli().load("owner_world").said(failed)


def utc(at):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def fresh():
    """A new id of 32 hex digits, never reused: a claim's, or the attempt of one invocation of the send."""
    return secrets.token_hex(16)


# --- the claim's form -------------------------------------------------------------------------------------------

def text_of(value):
    """The one JSON text, written with sorted keys, that every condition compares as a whole."""
    return json.dumps(value, sort_keys=True)


def target_problem(target):
    world = cli().load("owner_world")
    if not isinstance(target, dict) or set(target) != {"definition", "image"}:
        return "its target is not a definition and an image"
    if not isinstance(target["definition"], str) or not world.DEFINITION_ARN.fullmatch(target["definition"]):
        return "its target's definition is not a task definition's ARN"
    if not isinstance(target["image"], str) or not world.IMAGE.fullmatch(target["image"]):
        return "its target's image is not an image by digest"
    return None


def problem_of(claim):
    """Why a claim is not of its form by its phase; None when it is."""
    if not isinstance(claim, dict) or set(claim) != KEYS:
        return "it is not a mapping of at, attempt, id, outcome, phase and target"
    if not isinstance(claim["id"], str) or not ID.fullmatch(claim["id"]):
        return "its id is not 32 hex digits"
    try:
        if not isinstance(claim["at"], str) or not AT.fullmatch(claim["at"]):
            raise ValueError(claim["at"])
        datetime.datetime.strptime(claim["at"], "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return "its time is not a UTC time"
    phase, target, outcome, attempt = claim["phase"], claim["target"], claim["outcome"], claim["attempt"]
    if phase not in PHASES:
        return "its phase is none of claimed, recorded and sent"
    if phase != "sent" and attempt is not None:
        return f"a {phase} claim carries an attempt"
    if phase == "sent" and not (isinstance(attempt, str) and ID.fullmatch(attempt)):
        return "its attempt is not 32 hex digits"
    if phase == "claimed":
        return None if target is None and outcome is None else "a claimed claim carries a target or an outcome"
    why = target_problem(target)
    if why:
        return why
    if phase == "recorded":
        return None if outcome is None else "a recorded claim carries an outcome"
    if outcome is None or outcome == {"said": "accepted"}:
        return None
    if isinstance(outcome, dict) and set(outcome) == {"said", "code"} and outcome["said"] == "refused" and isinstance(outcome["code"], str) and outcome["code"]:
        return None
    return "its outcome is neither accepted nor refused with the service's code"


def claim_of(item):
    """(claim, its exact text) of the item's deploy_claim; (None, None) when there is none. Unreadable when it is not one
    JSON text of its form by its phase, written with sorted keys: a malformed claim is never taken for absence."""
    if not isinstance(item, dict) or CLAIM not in item:
        return None, None
    raw = item[CLAIM]
    text = raw.get("S") if isinstance(raw, dict) and set(raw) == {"S"} else None
    if not isinstance(text, str):
        raise Unreadable("the deploy's claim on the item is not a text")
    try:
        claim = json.loads(text)
    except ValueError:
        raise Unreadable("the deploy's claim on the item is not JSON") from None
    why = problem_of(claim)
    if why is None and text_of(claim) != text:
        why = "it is not the one text its sorted keys give"
    if why:
        raise Unreadable(f"the deploy's claim on the item does not read as one: {why}")
    return claim, text


def line(claim):
    """The claim in words: its phase, id, time, the attempt that marked it sent, target and the request's terminal answer."""
    parts = [claim["phase"], f"id {claim['id']}", f"acquired {claim['at']}"]
    if claim["phase"] == "sent":
        parts.append(f"attempt {claim['attempt']}")
    if claim["target"]:
        parts.append(f"target {claim['target']['definition']} with {claim['target']['image']}")
    out = claim["outcome"]
    if claim["phase"] == "sent":
        parts.append("no terminal answer recorded" if out is None else f"answered {out['said']}" + (f" ({out['code']})" if out.get("code") else ""))
    return ", ".join(parts)


# --- the item ------------------------------------------------------------------------------------------------------

class Seen:
    """The DynamoDB client, keeping the item its last read answered: the claim is read from the same answer as the
    store's own reading of the item as one activation or none."""

    def __init__(self, ddb):
        self.ddb, self.item, self.answered = ddb, None, False

    def get_item(self, **asked):
        self.item, self.answered = None, False
        answer = self.ddb.get_item(**asked)
        self.item, self.answered = (answer.get("Item") if isinstance(answer, dict) else None), isinstance(answer, dict)
        return answer


def read(ddb):
    """ONE strongly consistent read of the item: {exists, owner, claim, text, deploy}. Unreadable when it cannot be read,
    is not one activation or none (a malformed or partial activation is no inactive item), or holds no readable claim."""
    c = cli()
    store, seen = c.load("owner_store"), Seen(ddb)
    try:
        (_, state), _ = store.Step(seen, TABLE, None, c.load("owner"), c.load("origin_mover")).read()
    except store.Problem as problem:
        raise Unreadable(str(problem)) from None
    claim, text = claim_of(seen.item)
    deploy = (seen.item or {}).get("deploy")
    return {"exists": bool(seen.item), "owner": state, "claim": claim, "text": text,
            "deploy": deploy.get("S") if isinstance(deploy, dict) else None}


def update(ddb, expression, condition, values, names):
    """ONE conditional update: "ok" | "conflict" (the service's own failed condition: not applied) | "unknown" (it may
    have applied, or apply later)."""
    try:
        ddb.update_item(TableName=TABLE, Key=KEY, UpdateExpression=expression, ConditionExpression=condition,
                        ExpressionAttributeNames={k: NAMES[k] for k in names}, ExpressionAttributeValues=values, ReturnValues="NONE")
    except Exception as failed:  # noqa: BLE001 - only the service's own failed condition says "not applied"
        return "conflict" if cli().load("owner_store").code_of(failed) == CONFLICT else "unknown"
    return "ok"


def acquire_write(ddb, text):
    return update(ddb, "SET #c = :c", "attribute_exists(#k) AND attribute_not_exists(#o) AND attribute_not_exists(#ov) AND attribute_not_exists(#c)",
                  {":c": {"S": text}}, ["#k", "#c", "#o", "#ov"])


def record_write(ddb, held, text, record):
    return update(ddb, "SET #d = :d, #c = :c", "#c = :held AND attribute_not_exists(#o) AND attribute_not_exists(#ov)",
                  {":d": {"S": record}, ":c": {"S": text}, ":held": {"S": held}}, ["#c", "#d", "#o", "#ov"])


def replace_write(ddb, held, text):
    return update(ddb, "SET #c = :c", "#c = :held", {":c": {"S": text}, ":held": {"S": held}}, ["#c"])


def release_write(ddb, held):
    return update(ddb, "REMOVE #c", "#c = :held", {":held": {"S": held}}, ["#c"])


def again(ddb, what):
    """A read after a write that did not settle; PENDING (2) when it cannot be made."""
    try:
        return read(ddb)
    except Unreadable as bad:
        raise Stop(2, f"PENDING: {what}, and the item cannot be read now ({bad}); {SETTLE} settles or cancels the claim by what it says") from None


# --- what this run holds --------------------------------------------------------------------------------------------

def keep(path, text, confirmed):
    """This run's claim's exact text in STATE, and whether it was confirmed on the item: replaced whole, synced first.
    Unkept when it cannot be: only this failure is said as the file's."""
    new = Path(f"{path}.new")
    try:
        with open(new, "w", encoding="utf-8") as out:
            out.write(json.dumps({"text": text, "confirmed": confirmed}))
            out.flush()
            os.fsync(out.fileno())
        os.replace(new, path)
    except OSError as failed:
        raise Unkept(type(failed).__name__) from None


def held(path):
    """(claim, text, confirmed) as STATE keeps them; Stop(1) when it does not read as one claim of this run."""
    try:
        kept = json.loads(Path(path).read_text(encoding="utf-8"))
        claim, text = claim_of({CLAIM: {"S": kept["text"]}})
        confirmed = kept["confirmed"]
        if claim is None or not isinstance(confirmed, bool):
            raise ValueError("no claim")
    except (OSError, ValueError, KeyError, TypeError, Unreadable) as bad:
        raise Stop(1, f"this run's claim does not read from {path} ({type(bad).__name__}); nothing is sent") from None
    return claim, text, confirmed


# --- acquire ---------------------------------------------------------------------------------------------------------

def inactive(r):
    """Stop(1) unless the item exists with no owner and no claim."""
    if not r["exists"]:
        raise Stop(1, "REFUSED, nothing was changed: the lifecycle's state item does not exist (make setup-lifecycle makes it)")
    if r["owner"] is not None:
        raise Stop(1, f"REFUSED, nothing was changed: ownership is active (epoch {r['owner'].get('epoch')}): this deploy runs only before "
                      "activation; a deploy while an owner is active is not built")
    if r["claim"] is not None:
        raise Stop(1, f"REFUSED, nothing was changed: a deploy claim holds the item ({line(r['claim'])}); {SETTLE} settles or cancels it by what it says")


def service_read(ecs):
    """Stop(1) unless the existing service reads as the one ACTIVE service: a failed read is never taken for absence,
    and no service is made on this path."""
    try:
        answer = ecs.describe_services(cluster=CLUSTER, services=[SERVICE])
    except Exception as failed:  # noqa: BLE001 - nothing was read
        raise Stop(1, f"REFUSED, nothing was changed: the service could not be read ({said(failed)})") from None
    found = answer.get("services") if isinstance(answer, dict) else None
    one = found[0] if isinstance(found, list) and len(found) == 1 and isinstance(found[0], dict) else {}
    if not isinstance(answer, dict) or answer.get("failures") or one.get("serviceName") != SERVICE or one.get("status") != "ACTIVE":
        raise Stop(1, f"REFUSED, nothing was changed: the service {SERVICE} does not read as the one ACTIVE service of the cluster {CLUSTER}; "
                      "this deploy changes the existing service only")


def acquire(clients, path, now=time.time, new_id=None):
    ddb = clients["dynamodb"]
    try:
        r = read(ddb)
    except Unreadable as bad:
        raise Stop(1, f"REFUSED, nothing was changed: the lifecycle's state item does not read as one inactive item ({bad})") from None
    inactive(r)
    service_read(clients["ecs"])
    claim = {"at": utc(now()), "attempt": None, "id": (new_id or fresh)(), "outcome": None, "phase": "claimed", "target": None}
    text = text_of(claim)
    try:
        keep(path, text, False)                       # before the write: a claim whose answer is lost is still this run's
    except Unkept as failed:
        raise Stop(1, f"REFUSED, nothing was changed: this run's claim could not be kept in {path} ({failed})") from None
    written = acquire_write(ddb, text)
    if written == "ok":
        keep(path, text, True)
        say(f"claimed the item: {line(claim)}")
        return 0
    try:
        r = again(ddb, "the claim's write was not answered")
    except Stop:
        if written == "conflict":                     # the service's own failed condition: nothing was written
            raise Stop(1, "REFUSED, nothing was changed: the claim's condition failed, and the item cannot be read now") from None
        raise
    if r["text"] == text:
        keep(path, text, True)
        say(f"claimed the item (its write's answer was lost; the claim reads as this run's): {line(claim)}")
        return 0
    if written == "conflict":
        inactive(r)
        raise Stop(1, "REFUSED, nothing was changed: the item changed while it was claimed; run the deploy again")
    raise Stop(2, f"PENDING: whether the claim {claim['id']} was written is NOT KNOWN: it does not read as there and may still apply; nothing "
                  f"else was changed; a claim that appears later is cancelled by {SETTLE} (no deployment was sent under it)")


# --- record ----------------------------------------------------------------------------------------------------------

def read_back(ecs, definition, image):
    """Stop(1) unless the registered definition is exactly this deploy's: that ARN, that image by digest, one container
    with no entry point or command of its own, ADMISSION_AT_START=closed, not restartable (launch_facts, the owner's)."""
    world = cli().load("owner_world")
    try:
        answer = ecs.describe_task_definition(taskDefinition=definition)
        facts = world.launch_facts(answer.get("taskDefinition") if isinstance(answer, dict) else None, definition, Unreadable)
    except Unreadable as bad:
        raise Stop(1, f"REFUSED, nothing was sent: the registered task definition: {bad}") from None
    except Exception as failed:  # noqa: BLE001 - nothing was read
        raise Stop(1, f"REFUSED, nothing was sent: the registered task definition could not be read back ({said(failed)})") from None
    wrong = [why for bad, why in ((facts["containers"] != 1, f"it has {facts['containers']} containers"),
                                  (bool(facts["own"]), f"its container sets {facts['own']} of its own"),
                                  (facts["image"] != image, "its image is not this deploy's image by digest"),
                                  (not facts["closed"], "it does not start with ADMISSION_AT_START=closed"),
                                  (facts["restartable"], "its container may restart inside the task")) if bad]
    if wrong:
        raise Stop(1, "REFUSED, nothing was sent: the registered task definition is not this deploy's: " + "; ".join(wrong))


def record(clients, path, definition, image, now=time.time):
    claim, text, _ = held(path)
    if claim["phase"] != "claimed":
        raise Stop(1, f"this run's claim is {claim['phase']}, not claimed; nothing is recorded")
    target = {"definition": definition, "image": image}
    why = target_problem(target)
    if why:
        raise Stop(1, f"REFUSED, nothing was sent: {why}")
    read_back(clients["ecs"], definition, image)
    deploy = text_of({"at": utc(now()), "definition": definition, "image": image})
    new = text_of(dict(claim, phase="recorded", target=target))
    written = record_write(clients["dynamodb"], text, new, deploy)
    r = again(clients["dynamodb"], f"the record's write {'was confirmed' if written == 'ok' else 'did not settle'}")
    if r["text"] == new and r["deploy"] == deploy:          # its read-back must show both
        keep(path, new, True)
        say(f"recorded the target and the deploy's record: {line(r['claim'])}")
        return 0
    if written == "unknown" and r["text"] == text:
        raise Stop(2, "PENDING, nothing was sent: the record's write was not answered and the claim still reads as claimed: it may still apply")
    shown = line(r["claim"]) if r["claim"] else "no claim"
    raise Stop(1, f"REFUSED, nothing was sent: the item does not show this run's recorded claim with its record (it reads: {shown})")


# --- send ------------------------------------------------------------------------------------------------------------

def elsewhere(claim, r):
    """Why this attempt sends nothing, by the claim the item shows instead of its recorded one."""
    now = r["claim"]
    if now is None or now["id"] != claim["id"]:
        return f"REFUSED, nothing was sent: the claim {claim['id']} is no longer on the item" + (" (another run's claim is there and is left)" if now else "")
    if now["phase"] == "sent":
        return (f"REFUSED, nothing was sent by this attempt: the claim reads sent by another attempt ({line(now)}); that attempt's request is "
                f"settled by reading only: {SETTLE}")
    return f"REFUSED, nothing was sent: this run's claim no longer reads as recorded (it reads: {line(now)})"


def mark_sent(ddb, claim, text, sent):
    """THIS attempt's sent mark, CONFIRMED before any request: its write's success, or a read-back showing this attempt's
    exact text. A mark that lost its condition is never confirmed, whatever is read after it, and another attempt's sent
    text confirms nothing. A mark that was not answered and reads as still recorded is fenced: this run releases its
    recorded claim, so the mark can never apply; when the mark lands first, the release loses its condition and the read
    that follows confirms the mark."""
    written = replace_write(ddb, text, sent)
    if written == "ok":
        return
    if written == "conflict":                        # the service's own failed condition: this mark did not apply
        try:
            r = read(ddb)
        except Unreadable as bad:
            raise Stop(1, f"REFUSED, nothing was sent: the sent mark lost its condition, and the item cannot be read now ({bad})") from None
        raise Stop(1, elsewhere(claim, r) if r["text"] != text else "REFUSED, nothing was sent: the sent mark lost its condition")
    r = again(ddb, "the sent mark was not answered; nothing was sent")
    if r["text"] == sent:
        return
    if r["text"] != text:
        raise Stop(1, elsewhere(claim, r))
    fenced = release_write(ddb, text)
    if fenced == "ok":
        raise Stop(1, f"REFUSED, nothing was sent: the sent mark's answer was lost and the claim read as recorded; its claim {claim['id']} is "
                      "released, so the mark can never apply")
    r = again(ddb, "nothing was sent; the sent mark and its fence did not settle")
    if r["text"] == sent:
        say("the sent mark landed before its fence: confirmed by its read-back")
        return
    if r["text"] != text:
        raise Stop(1, elsewhere(claim, r))
    raise Stop(2, f"PENDING, nothing was sent: the claim still reads {line(r['claim'])}, and its sent mark and fence are not settled; {SETTLE} cancels it")


def unsent(clients, path, stop):
    """A stop of the send before its mark: nothing was sent, and this run's claim is cancelled as at any stop before the
    request. The refusal stands (1) only when that cancel ends resolved; otherwise PENDING (2). Both are said."""
    say(stop.words)
    if cancel(clients, path) == 0:
        return Stop(1, "REFUSED, nothing was sent; this run's claim is cancelled")
    return Stop(2, f"PENDING, nothing was sent: this run's claim is not known to be released; {SETTLE} settles or cancels it")


def send(clients, path, subnets, group, clock=time.monotonic, sleep=time.sleep, gate=None, new_attempt=None):
    try:
        claim, text, _ = held(path)
    except Stop as stop:                             # this run's recorded claim cannot be named, so it cannot be released
        raise Stop(2, f"PENDING, {stop.words}; this run's claim stays as it is; {SETTLE} settles or cancels it") from None
    try:
        if claim["phase"] != "recorded":
            raise Stop(1, f"this run's claim is {claim['phase']}, not recorded; nothing is sent")
        nets = subnets.split(",")
        if not all(SUBNET.fullmatch(net) for net in nets) or not GROUP.fullmatch(group):
            raise Stop(1, "REFUSED, nothing was sent: the subnets or the security group are not of their form")
    except Stop as stop:
        raise unsent(clients, path, stop) from None
    ddb, world = clients["dynamodb"], cli().load("owner_world")
    sent = dict(claim, attempt=(new_attempt or fresh)(), phase="sent")      # this invocation's own attempt, never another's
    mark_sent(ddb, claim, text, text_of(sent))
    try:                                             # ONE request, never sent again
        clients["ecs"].update_service(cluster=CLUSTER, service=SERVICE, taskDefinition=claim["target"]["definition"],
                                      networkConfiguration={"awsvpcConfiguration": {"subnets": nets, "securityGroups": [group], "assignPublicIp": "ENABLED"}},
                                      capacityProviderStrategy=[{"capacityProvider": CAPACITY, "weight": 1}], forceNewDeployment=True)
        outcome = {"said": "accepted"}
    except Exception as failed:  # noqa: BLE001 - only ECS's own refusal of this call says "no effect"
        code = world.error_code(failed)
        outcome = {"said": "refused", "code": code} if code in world.SCALE_REFUSED else None
        if outcome is None:
            say(f"the deployment's request was sent and its answer is NOT KNOWN ({said(failed)}); it is never sent again: the settled-target proof decides")
            return settle(clients, sent, clock, sleep, gate)
    say(f"ECS answered the deployment's request: {outcome['said']}" + (f" ({outcome['code']})" if outcome.get("code") else ""))
    answered = text_of(dict(sent, outcome=outcome))
    written = replace_write(ddb, text_of(sent), answered)
    if outcome["said"] == "accepted":              # the release reads the claim's exact text as it is then
        return settle(clients, dict(sent, outcome=outcome) if written == "ok" else sent, clock, sleep, gate)
    r = None if written == "ok" else again(ddb, "the request's answer was not written into the claim for sure")
    kept = r is None or r["text"] == answered
    if not kept and (r["claim"] is None or r["claim"]["id"] != claim["id"]):
        raise Stop(1, f"REFUSED by ECS ({outcome['code']}): the service was not changed; the claim {claim['id']} is no longer on the item")
    if not kept:
        raise Stop(2, f"PENDING: ECS refused the deployment ({outcome['code']}), and the refusal does not read as recorded on the claim; the claim "
                      f"stays sent; {SETTLE} releases it once it reads as recorded")
    released = release_write(ddb, answered)
    if released == "ok":
        raise Stop(1, f"REFUSED by ECS ({outcome['code']}): the service was not changed; the claim {claim['id']} is released")
    r = again(ddb, f"ECS refused the deployment ({outcome['code']}) and the claim's release did not settle")
    if r["claim"] is None or r["claim"]["id"] != claim["id"]:
        raise Stop(1, f"REFUSED by ECS ({outcome['code']}): the service was not changed; the claim {claim['id']} is no longer on the item")
    raise Stop(2, f"PENDING: ECS refused the deployment ({outcome['code']}); its claim still reads as there; {SETTLE} releases it")


# --- settle ----------------------------------------------------------------------------------------------------------

class Overrun(Exception):
    """A read the settlement's budget does not admit: it is not begun."""


class Budget:
    """The settled-target proof's ONE deadline, SETTLE_SECONDS from its beginning on a monotonic clock. Each read is
    admitted when it is about to begin, and only before the deadline (a read begun in time may finish after it).
    `refused` names the first read that was not begun."""

    def __init__(self, clock, seconds=SETTLE_SECONDS):
        self.clock, self.begin = clock, clock()
        self.end, self.refused = self.begin + seconds, None

    def admit(self, what):
        if self.clock() < self.end:
            return
        self.refused = self.refused or what
        raise Overrun(what)


class Admitted:
    """A client of the gate's reader whose every call is begun only when the budget admits it."""

    def __init__(self, client, budget, what):
        self.client, self.budget, self.what = client, budget, what

    def __getattr__(self, name):
        method = getattr(self.client, name)

        def call(*args, **kwargs):
            self.budget.admit(self.what)
            return method(*args, **kwargs)
        return call


GATE_READS = {"sts": "the account's read", "route53": "the hosted zones' read", "ssm": "the controller's credential's read"}


class Gate:
    """The public GET /_control/quiescence through the world activation reads it with (the controller's credential, never
    printed; no redirect followed), judged by activation's own gate proof. Each of the reader's reads (the account, the
    hosted zones, the credential) and the GET itself is begun only when the settlement's budget admits it (v .19)."""

    def __init__(self, clients, budget):
        self.clients = dict(clients, **{name: Admitted(clients[name], budget, what) for name, what in GATE_READS.items()})
        self.budget, self.world = budget, None

    def why(self, task):
        c = cli()
        if self.world is None:
            try:
                world = c.activation_world(self.clients, c.account_of(self.clients), c.zone_of(self.clients))
            except c.Refused as refused:
                return f"the gate's reader could not be prepared ({refused})"
            opened = world.open

            def admitted(request, **options):            # the GET, after the credential's read: its own admission
                self.budget.admit("the GET of the app's gate")
                return opened(request, **options)
            world.open, self.world = admitted, world
        try:
            c.gate_of(self.world.ask("GET", "/_control/quiescence"), task)
        except c.Refused as refused:
            return str(refused)
        return None


def proof(ecs, gate, target, budget):
    """Why the service is not settled on the target; None when it is: the PRIMARY deployment is the target and
    COMPLETED; one task RUNNING and none pending; that task of the target definition, with the target's image digest, on
    FARGATE; and the public gate answered by exactly that task, closed (section 9). Each read is admitted by the budget
    before it is begun (Overrun when it is not)."""
    budget.admit("the service's read")
    try:
        answer = ecs.describe_services(cluster=CLUSTER, services=[SERVICE])
    except Exception as failed:  # noqa: BLE001
        return f"the service could not be read ({said(failed)})"
    found = answer.get("services") if isinstance(answer, dict) else None
    s = found[0] if isinstance(found, list) and len(found) == 1 and isinstance(found[0], dict) else None
    if s is None or answer.get("failures") or s.get("status") != "ACTIVE":
        return "the service did not read as the one ACTIVE service"
    if (s.get("desiredCount"), s.get("runningCount"), s.get("pendingCount")) != (1, 1, 0):
        return f"the service shows desired {s.get('desiredCount')}, running {s.get('runningCount')}, pending {s.get('pendingCount')}"
    deployments = s.get("deployments") if isinstance(s.get("deployments"), list) else []
    primary = [d for d in deployments if isinstance(d, dict) and d.get("status") == "PRIMARY"]
    if s.get("taskDefinition") != target["definition"] or len(primary) != 1 or primary[0].get("taskDefinition") != target["definition"]:
        return "the service's PRIMARY deployment is not the target"
    if primary[0].get("rolloutState") != "COMPLETED":
        return f"the PRIMARY deployment is {primary[0].get('rolloutState')}, not COMPLETED"
    budget.admit("the service's task list")
    try:
        listing = ecs.list_tasks(cluster=CLUSTER, serviceName=SERVICE, desiredStatus="RUNNING")
        arns = listing.get("taskArns")
        if listing.get("nextToken") or not isinstance(arns, list):
            raise ValueError("not one whole list")
    except Exception as failed:  # noqa: BLE001
        return f"the service's tasks could not be listed ({said(failed)})"
    if len(arns) != 1 or not isinstance(arns[0], str):
        return f"the service lists {len(arns)} task(s), not one"
    budget.admit("the task's read")
    try:
        described = ecs.describe_tasks(cluster=CLUSTER, tasks=arns)
    except Exception as failed:  # noqa: BLE001
        return f"the task could not be read ({said(failed)})"
    tasks = described.get("tasks") if isinstance(described, dict) else None
    t = tasks[0] if isinstance(tasks, list) and len(tasks) == 1 and isinstance(tasks[0], dict) else None
    if t is None or described.get("failures") or t.get("taskArn") != arns[0]:
        return "the task did not read as the one listed"
    if t.get("lastStatus") != "RUNNING" or t.get("taskDefinitionArn") != target["definition"]:
        return f"the task is {t.get('lastStatus')} of {t.get('taskDefinitionArn')}, not RUNNING of the target"
    if t.get("capacityProviderName") != CAPACITY:
        return f"the task runs on {t.get('capacityProviderName')}, not {CAPACITY}"
    containers = t.get("containers")
    if not (isinstance(containers, list) and len(containers) == 1 and isinstance(containers[0], dict)
            and containers[0].get("imageDigest") == target["image"].split("@", 1)[1]):
        return "the task's one container does not run the target's image digest"
    budget.admit("the app's gate")                   # and each of the gate reader's own reads, one by one (Gate)
    return gate.why(arns[0])


def release_settled(ddb, claim):
    """After the proof: this claim released by its exact text as it reads now, the same in everything (its attempt
    included) but its outcome, which its own outcome write may have filled; a claim that reads otherwise is never removed,
    and a release that loses its condition removes nothing."""
    r = again(ddb, "the deployment is settled")
    now = r["claim"]
    if now is None or now["id"] != claim["id"]:
        say(f"the deployment is settled; the claim {claim['id']} is no longer on the item" + (" (another run's claim is there and is left)" if now else ""))
        return 0
    if dict(now, outcome=None) != dict(claim, outcome=None) or now["outcome"] not in (None, {"said": "accepted"}):
        raise Stop(2, f"PENDING: the deployment is settled, and the claim reads {line(now)}, which this proof does not release")
    released = release_write(ddb, r["text"])
    if released == "ok":
        say(f"released the claim {claim['id']}: the deployment is settled")
        return 0
    r = again(ddb, "the deployment is settled and the claim's release did not settle")
    if r["claim"] is None or r["claim"]["id"] != claim["id"]:
        say(f"the deployment is settled; the claim {claim['id']} is no longer on the item")
        return 0
    raise Stop(2, f"PENDING: the deployment is settled, and the claim still reads {line(r['claim'])}; {SETTLE} releases it")


def unsettled(claim, why):
    return Stop(2, f"PENDING: the deployment is not settled within {SETTLE_SECONDS / 60:g} minutes ({why}); the claim {claim['id']} stays sent; "
                   f"nothing is rolled back, sent again or released; {SETTLE} repeats the reads")


def settle(clients, claim, clock=time.monotonic, sleep=time.sleep, gate=None):
    """The settled-target proof within SETTLE_SECONDS on a monotonic clock, then the release. Every read is begun only
    while the budget admits it (one begun inside it may finish after it), the first one after each wait included. The
    budget passed, or a read not admitted: PENDING, the claim stays sent, nothing is rolled back, sent again or released."""
    if claim["phase"] != "sent" or claim["outcome"] not in (None, {"said": "accepted"}):
        raise Stop(1, f"the claim is {line(claim)}: the settled-target proof does not apply to it")
    budget = Budget(clock)
    gate, last = gate or Gate(clients, budget), None
    while True:
        try:
            why = proof(clients["ecs"], gate, claim["target"], budget)
        except Overrun:
            why = None
        if budget.refused is not None:              # also when the gate's reader turned its overrun into a reason
            raise unsettled(claim, f"{budget.refused} was not begun: the budget had ended" + (f"; before it: {last}" if last else ""))
        if why is None:
            break
        if why != last:
            say(f"not settled yet ({int(clock() - budget.begin)} s): {why}")
            last = why
        if clock() + POLL_SECONDS >= budget.end:
            raise unsettled(claim, why)
        sleep(POLL_SECONDS)
    say(f"settled: the target runs as the service's one task, on {CAPACITY}, with its gate closed")
    return release_settled(clients["dynamodb"], claim)


# --- cancel and recover ------------------------------------------------------------------------------------------------

def cancel(clients, path):
    """The run's end before anything was sent. 0: this run's claim was released now, or reads as released after it had
    been confirmed; 2: it may still be on the item (said); a sent claim and another run's claim are never removed."""
    try:
        claim, _, confirmed = held(path)
    except Stop:
        return 0 if not Path(path).exists() else 2         # no claim was kept: none was written by this run
    ddb = clients["dynamodb"]
    try:
        r = again(ddb, f"this run's claim {claim['id']} is not known to be released")
    except Stop as stop:
        say(stop.words)
        return 2
    now = r["claim"]
    if now is None or now["id"] != claim["id"]:
        if confirmed:
            say(f"this run's claim {claim['id']} is not on the item" + (" (another run's claim is there and is left)" if now else ""))
            return 0
        say(f"this run's claim {claim['id']} was not confirmed and does not read as there; a claim that appears later is cancelled by {SETTLE}")
        return 2
    if now["phase"] == "sent":
        say(f"this run's claim reads sent ({line(now)}): it is never cancelled; {SETTLE} settles it")
        return 2
    released = release_write(ddb, r["text"])
    if released != "ok":
        try:
            r = again(ddb, "the cancel did not settle")
        except Stop as stop:
            say(stop.words)
            return 2
        if r["claim"] is not None and r["claim"]["id"] == claim["id"]:
            say(f"this run's claim still reads {line(r['claim'])}; {SETTLE} settles or cancels it")
            return 2
    say(f"cancelled: no deployment was sent under the claim {claim['id']}")
    return 0


def recover(clients, clock=time.monotonic, sleep=time.sleep, gate=None):
    """make deploy-app ARGS=--settle, by what the claim says: claimed or recorded, cancelled; sent with a recorded
    refusal, released by that text (1); sent otherwise, released only on the settled-target proof (0), else PENDING."""
    ddb = clients["dynamodb"]
    try:
        r = read(ddb)
    except Unreadable as bad:
        raise Stop(1, f"REFUSED, nothing was changed: the item does not read with a readable claim ({bad})") from None
    claim = r["claim"]
    if claim is None:
        say("no deploy claim is on the item: nothing to settle")
        return 0
    if r["owner"] is not None:
        raise Stop(1, f"REFUSED, nothing was changed: the item holds an owner beside the claim ({line(claim)}); neither is changed")
    say(f"the claim on the item: {line(claim)}")
    if claim["phase"] == "sent" and claim["outcome"] in (None, {"said": "accepted"}):
        return settle(clients, claim, clock, sleep, gate)
    refused = claim["phase"] == "sent"
    if release_write(ddb, r["text"]) == "ok":
        if refused:
            raise Stop(1, f"the deployment was refused by ECS ({claim['outcome']['code']}); its claim {claim['id']} is released")
        say(f"cancelled: no deployment was sent under the claim {claim['id']}")
        return 0
    r = again(ddb, "the release did not settle")
    if r["claim"] is not None and r["claim"]["id"] == claim["id"]:
        raise Stop(2, f"PENDING: the claim changed while it was released and reads {line(r['claim'])}; {SETTLE} reads it again")
    if refused:
        raise Stop(1, f"the deployment was refused by ECS ({claim['outcome']['code']}); its claim {claim['id']} is no longer on the item")
    say(f"the claim {claim['id']} is no longer on the item" + (" (another run's claim is there and is left)" if r["claim"] else ""))
    return 0


# --- the command -------------------------------------------------------------------------------------------------------

def clients_of():
    """boto3's clients: one attempt each, bounded socket times, bound to this account's region."""
    import boto3
    from botocore.config import Config
    once = Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=10)
    return {name: boto3.client(name, region_name=REGION, config=once) for name in ("sts", "route53", "ecs", "ec2", "dynamodb", "ssm")}


def main(argv, given=None):
    shapes = {"acquire": 1, "record": 3, "send": 3, "cancel": 1, "recover": 0}
    if not argv or argv[0] not in shapes or len(argv) - 1 != shapes[argv[0]]:
        say(USAGE)
        return 1
    what, rest = argv[0], argv[1:]
    if what == "cancel" and not Path(rest[0]).exists():     # STATE is kept before the acquisition is sent: none was written
        say("no claim was kept by this run, so none was written; nothing to cancel")
        return 0
    try:
        c = given or clients_of()
    except Exception as failed:  # noqa: BLE001 - no client, nothing read or written
        if what in ("send", "cancel"):                      # this run's claim stays as it is: its cancel is not resolved
            say(f"PENDING, nothing was sent: AWS's clients could not be made ({type(failed).__name__}); this run's claim stays as it is; "
                f"{SETTLE} settles or cancels it")
            return 2
        say(f"REFUSED, nothing was changed: AWS's clients could not be made ({type(failed).__name__})")
        return 1
    try:
        if what == "acquire":
            return acquire(c, rest[0])
        if what == "record":
            return record(c, *rest)
        if what == "send":
            return send(c, *rest)
        if what == "cancel":
            return cancel(c, rest[0])
        return recover(c)
    except Stop as stop:
        say(stop.words)
        return stop.code
    except Unkept as failed:                          # only keep()'s failure (acquire, record): the run stops; its cancel reads the item
        say(f"REFUSED: this run's claim could not be kept in its file ({failed}); nothing is sent")
        return 1
    except Exception as failed:  # noqa: BLE001 - an error this helper does not expect: what it did is not denied
        say(f"PENDING: the {what} ended on an unexpected error ({type(failed).__name__}); what it changed is not known; {SETTLE} settles or "
            "cancels the claim by what it says")
        return 2


def flushed():
    """stdout and stderr flushed before the exit. A stream that cannot be (broken or closed: say() may have left a line
    in either) is pointed at /dev/null, so that the interpreter's own final flush cannot replace the call's exit code
    with 120."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            try:
                os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
            except (OSError, ValueError):
                pass


if __name__ == "__main__":
    code = main(sys.argv[1:])
    flushed()
    sys.exit(code)
