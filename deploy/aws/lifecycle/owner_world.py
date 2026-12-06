"""REQ-594 step 6 part 4 (b), b2.1b: the world of the function that runs the owner.
Its contract is the step 6 adapter design, sections 4 and 10 (v .5).

owner.step and origin_mover.step have no I/O of their own. owner_store gives them the state item for one step; this
module gives them everything else: the service's snapshot (ECS and the task's network interface), the app's gate and
readiness over HTTPS, the task count, what is wanted (the item intent#live), and the name's side of the mover's env
(Route 53 and the hand-over's mark). It decides nothing about the lifecycle. Its rules:

- Unknown is never a decision. A read that fails, answers late, answers in part or disagrees with itself raises the
  asking module's Unreadable, and that call changed nothing. "Not exactly one task" is never "no task", a task ECS no
  longer knows is not a stopped task, and an address that could not be read is not "no address".
- Every call is waited for on this module's own clock (within) and then left behind in its thread: socket times bound
  a connect and each wait for bytes, not a whole call. A read left behind changes nothing and its answer is never used;
  such reads are bounded in number. A CHANGE left behind (the task count, a name change, a gate command) may still be
  on its way: it is "unknown" ("unanswered" for the gate), and until it has returned no further change is launched from
  this runtime. The handler waits for it before its next step (settle).
- A change of the task count or of the name is bound, BEFORE its worker starts, to the operation it is for (the owner's
  operation id with its count; the mover's claim with exactly the batch journalled for it), and it is waited for until
  ONE deadline: the end of the invocation's remaining time less what is kept back for its receipt (an allowance, not a
  bound: the store's calls are not bounded), read immediately before the request and renewed by nothing. An answer or error that comes after that is classified by the same table
  as one in time and, when it is terminal (accepted or refused), kept as that very operation's receipt (late): it
  refines an unknown and is never anybody else's. A gate command's late answer is dropped: the same numbered command
  is repeated.
- A change is launched only when the invocation's remaining time covers the least time a change is begun with and what
  is kept back for its receipt; otherwise it is "unsent", said BEFORE the request.
- The worker that receives the answer of a change of the task count or of the name classifies it, and when it is
  terminal gives its receipt to the handler's `note` BEFORE the answer is anybody's (the contract's section 6, v .8):
  the recovery copy is written before the owner or the mover can make a store call with that answer. The operation, the
  classifier, the owner's epoch and the invocation's request id are bound before the worker starts. When the copy
  cannot be written the answer is not given to the step at all: Unlogged is raised in its place.
- A change's worker is in `behind` from before its thread starts until its result is taken, so that a look at what
  still lives (alive) misses none, also not one that is classifying its answer or writing its copy.
- What the service refused is said only from the structured error of that very call; every other failure is unknown.
- The controller's credential is read once per invocation (fresh) and is never part of a result, a receipt or a text.

It has no client of its own: its caller gives it boto3's clients for ecs, ec2, dynamodb, ssm and route53, each built
with exactly one attempt and bounded socket times, the settings (config), the three sibling modules, and two things
only the handler knows: the invocation's remaining seconds and what is kept back of them for a receipt.
"""
import ipaddress
import json
import math
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.request

READ_SECONDS = 8.0          # one read, at most, on this module's own clock
CHANGE_SECONDS = 10.0       # the least time a change of the task count or of the name is BEGUN with; it is waited for until the invocation's one deadline
HTTP_SECONDS = 8.0          # one request to the app, at most; HTTP_TIMEOUT bounds each single wait on its socket
HTTP_TIMEOUT = 5.0
READS_BEHIND = 4            # reads this runtime went on without that may be unanswered at once; a further read is then not begun
BODY_LIMIT = 64 * 1024      # of an answer's body that is read; a longer one is not taken as the answer's object
COMMAND_LIMIT = 1024        # what the app takes as an admission command (backend/control.py)
TASKS_PER_READ = 100        # DescribeTasks takes at most 100 tasks
PAGE = 100                  # record sets in the one answer the name is read from
APP_URL = "https://app.testrobin.ai"
USER_AGENT = "TestRobin-owner/1 (REQ-594)"       # the firewall refuses a request without a User-Agent
CONTROL_HEADER = "X-TestRobin-Control"
INTENT_KEY = {"pk": {"S": "intent#live"}}
KINDS = ("wake", "sleep", "back", "direct", "commit", "leave", "retry")
SLEEP_BEHIND, SLEEP_AHEAD = 10 * 60, 60          # a sleep is wanted while its time is no further than this from the clock
SCALE_REFUSED = ("AccessDeniedException", "ClusterNotFoundException", "ServiceNotFoundException", "ServiceNotActiveException", "InvalidParameterException")
NAME_REFUSED = ("InvalidChangeBatch", "InvalidInput", "NoSuchHostedZone", "AccessDenied", "PriorRequestNotComplete")      # deploy/aws/origin.py's REFUSED
SETTINGS = {"table": "LIFECYCLE_TABLE", "service_arn": "ECS_SERVICE_ARN", "app_url": "APP_URL", "credential_param": "CONTROL_CREDENTIAL_PARAM",
            "zone": "ORIGIN_ZONE_ID", "name": "ORIGIN_NAME", "mark_param": "HANDOVER_MARK_PARAM"}
SERVICE_ARN = re.compile(r"arn:aws:ecs:([a-z0-9-]+):([0-9]{12}):service/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)")
DEFINITION_ARN = re.compile(r"arn:aws:ecs:[a-z0-9-]+:[0-9]{12}:task-definition/[A-Za-z0-9_-]+:[1-9][0-9]*")
IMAGE = re.compile(r"[0-9a-z][0-9a-z._/:-]*@sha256:[0-9a-f]{64}")
INTERFACE = re.compile(r"eni-[0-9a-f]+")
CHANGE_ID = re.compile(r"/change/[A-Z0-9]+")      # deploy/aws/setup_origin_name.py's
HEX = re.compile(r"[0-9a-f]{32,}")


def config(env=None):
    """The function's settings from its environment; a missing or malformed one stops it (no silent default)."""
    env = os.environ if env is None else env
    missing = [name for name in SETTINGS.values() if not env.get(name)]
    if missing:
        raise RuntimeError(f"the owner's function: {', '.join(missing)} not set (REQ-594)")
    cfg = {key: env[name] for key, name in SETTINGS.items()}
    found = SERVICE_ARN.fullmatch(cfg["service_arn"])
    if not found:
        raise RuntimeError("the owner's function: ECS_SERVICE_ARN must be the service's ARN in its long form, arn:aws:ecs:<region>:<account>:service/<cluster>/<service>")
    region, account, cluster, service = found.groups()
    cfg.update(cluster=cluster, service=service, cluster_arn=f"arn:aws:ecs:{region}:{account}:cluster/{cluster}")
    if cfg["app_url"] != APP_URL:
        raise RuntimeError(f"the owner's function: APP_URL must be exactly {APP_URL}, the public name over HTTPS")
    if not re.fullmatch(r"Z[A-Z0-9]+", cfg["zone"]) or not re.fullmatch(r"[a-z0-9.-]+\.", cfg["name"]):
        raise RuntimeError("the owner's function: ORIGIN_ZONE_ID must be a hosted zone's id and ORIGIN_NAME a lower-case name with its final dot")
    return cfg


class Late(Exception):
    """A call did not answer within its time on this module's clock; it stays behind in its thread."""


class Unlogged(Exception):
    """The terminal answer of a change came and its recovery copy could not be written. The answer is NOT given to the
    step that waits for it, so that no store call is tried with a receipt that has no copy; this is raised in its
    place, past every catch that classifies what a service said. It carries the receipt, which the handler retained
    before the write was tried."""

    def __init__(self, receipt):
        super().__init__("the recovery copy of a change's terminal answer could not be written; the step is ended before any store call, and the handler holds "
                         f"its receipt: {json.dumps(receipt, sort_keys=True)}")
        self.receipt = receipt


class Left:
    """A call this module went on without: its thread, where its answer or error arrives (`box`), and for a change
    `receipt`: the function, made BEFORE the worker was started, that turns that answer or error into the receipt of
    the very operation the request was bound to. None for a call whose late answer is not used."""

    def __init__(self, thread, box, receipt):
        self.thread, self.box, self.receipt = thread, box, receipt


def within(seconds, call, behind=None, receipt=None):
    """call()'s answer, waited for until ONE deadline on this thread's own clock: `seconds` from now, fixed BEFORE the
    worker is started, so that starting it is inside the wait, and renewed by nothing. A call that has not returned by
    then stays in its daemon thread and Late is raised. `behind`, when given, holds the call as a Left (with `receipt`)
    from BEFORE its thread starts until its result is taken here: a worker that was launched is in that list whatever
    happens between its start and its end, and one that did not return in time simply stays there. An exception of the
    call is raised here as it was."""
    box = {}

    def work():
        try:
            box["answer"] = call()
        except BaseException as failed:  # noqa: BLE001 - handed to the waiting thread, which raises it
            box["failure"] = failed
    end = time.monotonic() + seconds
    thread = threading.Thread(target=work, name="owner-world", daemon=True)
    left = Left(thread, box, receipt)
    if behind is not None:
        behind.append(left)                              # registered before it runs
    try:
        thread.start()
    except BaseException:                                # never started: nothing of it is behind
        if behind is not None:
            behind.remove(left)
        raise
    thread.join(max(0.0, end - time.monotonic()))        # only what is left of the wait once the worker runs
    if thread.is_alive():
        raise Late(f"no answer within {seconds:g} s")
    if behind is not None:
        behind.remove(left)                              # it has returned, and its result is taken here
    if "failure" in box:
        raise box["failure"]
    return box["answer"]


def error_code(failed):
    """The service's own code from the structured error of THIS call (botocore's ClientError carries it), else None."""
    response = getattr(failed, "response", None)
    code = (response.get("Error") or {}).get("Code") if isinstance(response, dict) else None
    return code if isinstance(code, str) and code else None


def said(failed):
    """A failure in a word, for a text: the service's code, the time-out's own sentence, or the exception's type. Never
    an exception's message, which this module does not control."""
    if isinstance(failed, Late):
        return str(failed)
    inner = getattr(failed, "reason", None)          # urllib wraps what went wrong with the connection
    return error_code(failed) or type(inner if isinstance(inner, BaseException) else failed).__name__


def whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def text(value):
    return isinstance(value, str) and bool(value)


def plain(value):
    """A DynamoDB attribute value as plain Python; a type the lifecycle's items do not use is a ValueError."""
    (kind, raw), = value.items()
    if kind in ("S", "BOOL"):
        return raw
    if kind == "N":
        return int(raw) if re.fullmatch(r"-?[0-9]+", raw) else float(raw)
    if kind == "NULL":
        return None
    if kind == "M":
        return {key: plain(inner) for key, inner in raw.items()}
    if kind == "L":
        return [plain(inner) for inner in raw]
    raise ValueError(f"a DynamoDB type the lifecycle's items do not use: {kind}")


# --- the app over HTTPS ---------------------------------------------------------------------------------------

class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is not followed: the credential is never sent on to another address. Its status is the answer."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener(context=None):
    """An opener that verifies TLS (against the system's roots, unless a test gives its own context), follows no
    redirect and takes no proxy from the environment."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context or ssl.create_default_context()), NoRedirect)


def one_object(raw):
    """The body as its one JSON object; None when it is longer than the limit or is anything else."""
    if not isinstance(raw, bytes) or len(raw) > BODY_LIMIT:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def fetch(open_, request):
    """(status, body) of ONE request, its body read up to the limit."""
    try:
        with open_(request, timeout=HTTP_TIMEOUT) as answer:
            return answer.status, one_object(answer.read(BODY_LIMIT + 1))
    except urllib.error.HTTPError as other:           # a status urllib does not hand back as an answer is still the app's answer
        try:
            return other.code, one_object(other.read(BODY_LIMIT + 1))
        finally:
            other.close()


# --- the reviewed launch -----------------------------------------------------------------------------------------

def deploy_record(record, bad):
    """The deploy's record as read off the state item: None when there is none, the record when it has exactly its
    form, else Unreadable. Unknown is no mismatch: nothing is halted on a record that does not read."""
    if record is None:
        return None
    if not isinstance(record, dict) or set(record) != {"definition", "image", "at"} or not text(record["at"]) \
            or not isinstance(record["definition"], str) or not DEFINITION_ARN.fullmatch(record["definition"]) \
            or not isinstance(record["image"], str) or not IMAGE.fullmatch(record["image"]):
        raise bad("the deploy's record on the state item does not read as one (a definition's ARN, an image by digest, a time)")
    return record


def launch_facts(definition, arn, bad):
    """What the reviewed launch is judged by, from ONE task definition as ECS describes it."""
    containers = definition.get("containerDefinitions") if isinstance(definition, dict) else None
    if not isinstance(definition, dict) or definition.get("taskDefinitionArn") != arn or not isinstance(containers, list) or not containers:
        raise bad("the task definition did not read as the one asked")
    facts = {"containers": len(containers), "image": None, "own": None, "closed": False, "restartable": False}
    for c in containers:
        policy = c.get("restartPolicy") if isinstance(c, dict) else None
        lists = isinstance(c, dict) and all(isinstance(c.get(key, []), list) for key in ("entryPoint", "command", "environment", "secrets"))
        if not lists or not text(c.get("image")) or (policy is not None and not (isinstance(policy, dict) and isinstance(policy.get("enabled"), bool))):
            raise bad("a container of the task definition did not read")
        facts["restartable"] = facts["restartable"] or bool(policy and policy["enabled"])
        facts["own"] = facts["own"] or ("an entry point" if c.get("entryPoint") else "a command" if c.get("command") else None)
    if len(containers) == 1:
        one = containers[0]
        named = lambda rows: [row for row in rows if isinstance(row, dict) and row.get("name") == "ADMISSION_AT_START"]      # noqa: E731
        start, hidden = named(one.get("environment") or []), named(one.get("secrets") or [])
        facts.update(image=one["image"], closed=len(start) == 1 and start[0].get("value") == "closed" and not hidden)
    return facts


def override_problem(task, bad):
    """Why the running task ITSELF is not the reviewed launch: a container override of its own that carries a command,
    an environment or environment files (ECS lets a task replace all three). None when it carries none."""
    overrides = task.get("overrides")
    rows = (overrides.get("containerOverrides") or []) if isinstance(overrides, dict) else None if overrides is not None else []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise bad("the task's overrides did not read")
    for row in rows:
        for key, what in (("command", "a command"), ("environment", "an environment"), ("environmentFiles", "environment files")):
            if not isinstance(row.get(key) or [], list):
                raise bad("the task's overrides did not read")
            if row.get(key):
                return f"the running task overrides its container with {what} of its own"
    return None


def launch_problem(facts, arn, record):
    """Why a task of this definition is not the reviewed launch, in words; None when it is (the contract's section 4)."""
    if facts["containers"] != 1:
        return f"it has {facts['containers']} containers, not the one reviewed container"
    if facts["own"]:
        return f"its container sets {facts['own']} of its own, so the image's own process is not what runs"
    if record is None:
        return "no deploy has recorded what it registered"
    if record["definition"] != arn:
        return "it is not the task definition the deploy recorded"
    if record["image"] != facts["image"]:
        return "its image is not the one the deploy recorded"
    return None


# --- what is wanted ------------------------------------------------------------------------------------------------

def whole_token(token):
    """Whether a commit's token carries the members the owner's contract names (section 4b, v .17: the generation
    included), each of its type."""
    name = token.get("name") if isinstance(token, dict) else None
    return (isinstance(name, dict) and whole(token.get("seq")) and token["seq"] >= 1 and whole(token.get("gen")) and token["gen"] >= 0
            and all(text(token.get(key)) for key in ("epoch", "task", "start", "definition", "address"))
            and whole(name.get("revision")) and text(name.get("claim")) and text(name.get("id")))


ROUTE_KINDS = ("direct", "commit", "leave", "back", "retry")


def route_of(op, bad):
    """The latest route intent as ONE typed value (the owner's contract 4b, v .17, D3). The OLD form (neither an epoch
    nor a generation) is recognised by its kind and its whole sequence alone: {kind, seq, old: True}, which the owner
    refuses once and marks seen; it is never Unreadable. The new form is {kind, seq, epoch, gen, old: False}, with `for`
    and `token` for a commit, `leave` for a back (a sequence, or null, which rule 5 never takes) and `leave` for a retry
    (a sequence: the leave it retries); a present member that is malformed is Unreadable."""
    kind, seq = op["kind"], op["seq"]
    if "epoch" not in op and "gen" not in op:
        return {"kind": kind, "seq": seq, "old": True}
    if not (text(op.get("epoch")) and whole(op.get("gen")) and op["gen"] >= 0):
        raise bad(f"what is wanted: a {kind} intent without its owner's epoch and a whole generation")
    route = {"kind": kind, "seq": seq, "epoch": op["epoch"], "gen": op["gen"], "old": False}
    if kind == "commit":
        if not (whole(op.get("for")) and 1 <= op["for"] < seq and whole_token(op.get("token"))):
            raise bad("what is wanted: a commit without the direct sequence it is for, or without a whole token")
        token = op["token"]                           # v .19: a commit for D is for its token's D, of the intent's epoch and generation
        if (token["seq"], token["epoch"], token["gen"]) != (op["for"], op["epoch"], op["gen"]):
            raise bad(f"what is wanted: a commit for the direct {op['for']} (epoch {op['epoch']}, generation {op['gen']}) carries the token of the direct "
                      f"{token['seq']} (epoch {token['epoch']}, generation {token['gen']})")
        route.update({"for": op["for"], "token": token})
    elif kind == "back":
        leave = op.get("leave")
        if leave is not None and not (whole(leave) and leave >= 1):
            raise bad("what is wanted: a back whose leave is neither a sequence nor null")
        route["leave"] = leave
    elif kind == "retry":
        if not (whole(op.get("leave")) and op["leave"] >= 1):
            raise bad("what is wanted: a retry without the leave it retries")
        route["leave"] = op["leave"]
    return route


def wanted_of(item, now, bad):
    """What is wanted, from the item intent#live as plain values (the contract's section 10; the owner's 4b, v .17):
    the pending wakes, the sleep within its window, and the latest route intent (route_of), or None."""
    want = {"wake": 0, "sleep": 0, "route": None}
    wake, seq, op = item.get("wake_pending", 0), item.get("seq"), item.get("op")
    if not whole(wake) or wake < 0:
        raise bad("what is wanted: wake_pending is not a whole number")
    want["wake"] = wake
    if seq is None and op is None:                    # nobody but a visitor has asked anything yet
        return want
    if not (whole(seq) and seq >= 1 and isinstance(op, dict) and op.get("kind") in KINDS and whole(op.get("seq")) and op["seq"] == seq and finite(op.get("at"))):
        raise bad("what is wanted: the latest operator intent does not read as one (its kind, its sequence or its time)")
    kind = op["kind"]
    if kind == "sleep":
        if op.get("force", False) is not False:
            raise bad("what is wanted: a forced sleep is no intent of the first cycle, and it is never taken for an ordinary sleep")
        if -SLEEP_AHEAD <= now - op["at"] <= SLEEP_BEHIND:
            want["sleep"] = op["seq"]
    elif kind in ROUTE_KINDS:
        want["route"] = route_of(op, bad)
    return want


# --- the world ------------------------------------------------------------------------------------------------------

class World:
    """Everything one runtime's steps ask of AWS and of the app, outside the state item. Make ONE per runtime: it
    keeps the task definitions it has read (a revision does not change) and the changes it went on without."""

    def __init__(self, clients, cfg, owner, mover, store, remaining, reserve, open_=None, clock=time.time):
        self.ecs, self.ec2, self.ddb, self.ssm, self.r53 = (clients[name] for name in ("ecs", "ec2", "dynamodb", "ssm", "route53"))
        self.cfg, self.owner, self.mover, self.store = cfg, owner, mover, store
        self.remaining, self.reserve = remaining, reserve       # seconds left in the invocation (a call); seconds kept back of them for a receipt (an allowance)
        self.note, self.request = None, None                    # the handler's: note(receipt, epoch, request) -> whether the copy is written; the invocation's request id
        self.open, self.clock = open_ or opener().open, clock
        self.definitions, self.cached = {}, None
        self.behind, self.idle, self.lates = [], [], []      # changes left behind; reads left behind; receipts of changes that answered late
        self.names = Names(self)

    def fresh(self):
        """A new invocation begins: the credential is read again when it is first needed."""
        self.cached = None

    def step(self):
        """owner.step's env for ONE step. The name's side is made for that step too: it binds a change of the name to
        the claim the step journalled for it."""
        names = StepNames(self.names)
        names.step = step = self.store.Step(self.ddb, self.cfg["table"], names, self.owner, self.mover)
        return Env(self, step)

    def harvest(self):
        """Take every change that has returned out of `behind`. Its answer or error, classified by the same table as
        one in time, is the receipt of the operation it was bound to before its worker started, when it is terminal
        (accepted or refused): it is kept for late(). Any other late outcome settles nothing and is dropped, and so
        is a gate command's late answer (the same numbered command is repeated)."""
        still = []
        for left in self.behind:
            if left.thread.is_alive():
                still.append(left)
            elif left.receipt is not None:
                failure = left.box.get("failure")         # Unlogged carries the terminal receipt whose copy the worker could not write
                found = failure.receipt if isinstance(failure, Unlogged) else left.receipt(left.box.get("answer"), failure)
                if found is not None:
                    self.lates.append(found)
        self.behind[:] = still

    def outstanding(self):
        """How many changes this runtime went on without have still not returned."""
        self.harvest()
        return len(self.behind)

    def alive(self):
        """Whether a change this runtime launched is still in its worker, also one that is classifying its answer or
        writing its copy. It only looks: it takes no result, writes nothing and waits for nothing."""
        return any(left.thread.is_alive() for left in list(self.behind))

    def noted(self, call, receipt, epoch):
        """The worker's body for a change of the task count or of the name: call(), and when what came back is terminal
        for the operation the request was bound to, its recovery copy through the handler's `note`, BEFORE the answer
        is anybody's (the contract's section 6). The classifier (`receipt`), the owner's epoch as this step read it
        and the invocation's request id are bound here, before the worker starts. When the copy cannot be written the
        answer is not returned: Unlogged is raised with the receipt, which the handler has retained."""
        note, request = self.note, self.request

        def work():
            answer = failed = None
            try:
                answer = call()
            except Exception as error:  # noqa: BLE001 - classified like an answer, and raised again below as it was
                failed = error
            found = receipt(answer, failed) if note is not None else None
            if found is not None and not note(found, epoch, request):
                raise Unlogged(found)
            if failed is not None:
                raise failed
            return answer
        return work

    def settle(self, seconds):
        """Wait at most `seconds` for the changes this runtime went on without; how many have still not returned."""
        end = time.monotonic() + seconds
        for left in list(self.behind):
            left.thread.join(max(0.0, end - time.monotonic()))
        return self.outstanding()

    def late(self):
        """The receipts of changes that answered after this module went on without them, oldest first, each in its
        operation's own form ({"op", "kind", "outcome", "detail"} for the task count, {"claim", "outcome", "detail"}
        for the name) and bound to the operation its request was sent for. They are the caller's from here on."""
        self.harvest()
        found, self.lates = self.lates, []
        return found

    def room(self, bound):
        """Whether the invocation's remaining time covers a gate command of that bound and what is kept back for a receipt."""
        return self.remaining() >= bound + self.reserve

    def change_wait(self):
        """How long a change that is begun NOW is waited for: until the ONE deadline of this invocation, the end of its
        remaining time less what is kept back for the receipt. None when not even the least time a change is begun with
        is left. It is asked immediately before the request, after every preparation, and nothing renews it."""
        left = self.remaining() - self.reserve
        return left if left >= CHANGE_SECONDS else None

    def awaited(self, seconds, call):
        """A read's answer within its time. A read left behind changes nothing and is not waited for, but such reads
        are bounded in number: with READS_BEHIND of them still unanswered a further one is not begun (Late, at once)."""
        self.idle[:] = [left for left in self.idle if left.thread.is_alive()]
        if len(self.idle) >= READS_BEHIND:
            raise Late(f"{len(self.idle)} earlier reads of this function have not returned, and no further one is begun")
        return within(seconds, call, self.idle)

    def read(self, what, call, bad=None):
        bad = bad or self.owner.Unreadable
        try:
            answer = self.awaited(READ_SECONDS, call)
        except Exception as failed:  # noqa: BLE001 - whatever the client raised, and a late answer: nothing was read
            raise bad(f"{what} could not be read ({said(failed)})") from None
        if not isinstance(answer, dict):
            raise bad(f"{what} did not read as an answer")
        return answer

    def now(self):
        return self.clock()

    def new_id(self):
        return secrets.token_hex(16)

    # --- the service's snapshot -----------------------------------------------------------------------------------
    def service(self, asked, record):
        """ONE snapshot that agrees with itself, or Unreadable. `asked` are the task ARNs the owner asks about (the
        bound task and every task seen during a stop); `record` is the deploy's record as the step read it."""
        cfg, bad = self.cfg, self.owner.Unreadable
        record = deploy_record(record, bad)
        if not isinstance(asked, list) or not all(text(arn) for arn in asked):
            raise bad("the owner's state names a task that is no ARN")
        asked = list(dict.fromkeys(asked))
        answer = self.read("the service", lambda: self.ecs.describe_services(cluster=cfg["cluster"], services=[cfg["service"]]))
        found = answer.get("services")
        s = found[0] if isinstance(found, list) and len(found) == 1 and isinstance(found[0], dict) else {}
        if answer.get("failures") or s.get("status") != "ACTIVE" or (s.get("serviceArn"), s.get("clusterArn")) != (cfg["service_arn"], cfg["cluster_arn"]):
            raise bad("the service did not read as the one ACTIVE service of the settings")
        if not all(whole(s.get(key)) and s[key] >= 0 for key in ("desiredCount", "runningCount", "pendingCount")) or not text(s.get("taskDefinition")):
            raise bad("the service's counts or its task definition did not read")
        listing = self.read("the service's tasks", lambda: self.ecs.list_tasks(cluster=cfg["cluster"], serviceName=cfg["service"], desiredStatus="RUNNING"))
        listed = listing.get("taskArns")
        if listing.get("nextToken") or not isinstance(listed, list) or not all(text(arn) for arn in listed) or len(set(listed)) != len(listed):
            raise bad("the service's tasks did not read as one whole list")
        every = listed + [arn for arn in asked if arn not in listed]
        if len(every) > TASKS_PER_READ:
            raise bad(f"more tasks than one read covers ({len(every)})")
        tasks, failed = {}, []
        if every:
            described = self.read("the tasks", lambda: self.ecs.describe_tasks(cluster=cfg["cluster"], tasks=every))
            for task in described.get("tasks") or []:
                arn = task.get("taskArn") if isinstance(task, dict) else None
                if arn not in every or arn in tasks or not text(task.get("lastStatus")) or not text(task.get("taskDefinitionArn")):
                    raise bad("the tasks' description holds a task that was not asked, a task twice, or one without its status")
                tasks[arn] = task
            failed = [failure.get("arn") if isinstance(failure, dict) else None for failure in described.get("failures") or []]
            if any(arn not in every for arn in failed) or any(arn in failed or arn not in tasks for arn in listed):
                raise bad("a listed task is missing from the tasks' description or has a failure there")
        running = sum(1 for task in tasks.values() if task["lastStatus"] == "RUNNING")
        if running != s["runningCount"]:              # a running task that is neither listed nor known would be invisible
            raise bad(f"the service counts {s['runningCount']} running task(s) and the tasks read show {running}")
        snap = {"task": None, "definition": None, "address": None, "listed": list(listed), "running": s["runningCount"], "pending": s["pendingCount"], "desired": s["desiredCount"],
                "selected": s["taskDefinition"], "closed_at_start": False, "restartable": False, "unadoptable": None,
                "stopped": [arn for arn in asked if arn in tasks and arn not in failed and tasks[arn]["lastStatus"] == "STOPPED"]}
        if len(listed) == 1 and tasks[listed[0]]["lastStatus"] == "RUNNING":
            one = tasks[listed[0]]
            facts, own = self.definition(one["taskDefinitionArn"]), override_problem(one, bad)
            snap.update(task=listed[0], definition=one["taskDefinitionArn"], address=self.address(one), closed_at_start=facts["closed"] and own is None,
                        restartable=facts["restartable"], unadoptable=launch_problem(facts, one["taskDefinitionArn"], record) or own)
        return snap

    def definition(self, arn):
        if arn not in self.definitions:
            answer = self.read("the task definition", lambda: self.ecs.describe_task_definition(taskDefinition=arn))
            self.definitions[arn] = launch_facts(answer.get("taskDefinition"), arn, self.owner.Unreadable)
        return self.definitions[arn]

    def address(self, task):
        """The task's public address: a global IPv4 address, or None on a POSITIVE reading that it has none."""
        bad = self.owner.Unreadable
        cards = [a for a in task.get("attachments") or [] if isinstance(a, dict) and a.get("type") == "ElasticNetworkInterface"]
        ids = [d.get("value") for d in cards[0].get("details") or [] if isinstance(d, dict) and d.get("name") == "networkInterfaceId"] if len(cards) == 1 else []
        if len(cards) != 1 or cards[0].get("status") != "ATTACHED" or len(ids) != 1 or not isinstance(ids[0], str) or not INTERFACE.fullmatch(ids[0]):
            raise bad("the task does not show exactly one attached network interface")
        answer = self.read("the task's network interface", lambda: self.ec2.describe_network_interfaces(NetworkInterfaceIds=ids))
        found = answer.get("NetworkInterfaces")
        if not isinstance(found, list) or len(found) != 1 or not isinstance(found[0], dict) or found[0].get("NetworkInterfaceId") != ids[0]:
            raise bad("the task's network interface did not read as the one asked")
        link = found[0].get("Association")
        public = link.get("PublicIp") if isinstance(link, dict) else None
        if (link is not None and not isinstance(link, dict)) or (public is not None and not isinstance(public, str)):
            raise bad("the network interface's public address did not read")
        if public is None:
            return None
        try:
            address = ipaddress.IPv4Address(public)
        except ValueError:
            raise bad("the network interface's public address is not an IPv4 address") from None
        return public if str(address) == public and address.is_global else None

    # --- the app -----------------------------------------------------------------------------------------------------
    def credential(self):
        """The controller's credential, read once per invocation; None when it cannot be read as one."""
        if self.cached is None:
            try:
                value = self.awaited(READ_SECONDS, lambda: self.ssm.get_parameter(Name=self.cfg["credential_param"], WithDecryption=True))["Parameter"]["Value"]
            except Exception:  # noqa: BLE001 - absent, denied, unreachable, late, or another shape: the app cannot be asked
                return None
            value = value.strip() if isinstance(value, str) else ""       # SSM's value carries a trailing newline
            self.cached = value if HEX.fullmatch(value) else None
        return self.cached

    def ask(self, method, path, body=None, change=False):
        """ONE request to the app: ("answered", status, body or None) | ("unanswered", why)."""
        key = self.credential()
        if key is None:
            return "unanswered", "not sent: the controller's credential could not be read"
        if change and self.outstanding():             # the last checks before a change: after the credential's read, which takes time
            return "unanswered", "not sent: an earlier change of this function has not returned"
        if change and not self.room(HTTP_SECONDS):
            return "unanswered", "not sent: the invocation's time is too short for it"
        headers = {CONTROL_HEADER: key, "User-Agent": USER_AGENT, "Cache-Control": "no-cache"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.cfg["app_url"] + path, data=body, method=method, headers=headers)
        try:                                          # a gate command left behind bars the next change; its late answer is not used
            status, answer = within(HTTP_SECONDS, lambda: fetch(self.open, request), self.behind) if change else self.awaited(HTTP_SECONDS, lambda: fetch(self.open, request))
        except Exception as failed:  # noqa: BLE001 - no answer, whatever the reason; only its kind is said
            return "unanswered", said(failed)
        return "answered", status, answer

    def gate(self, command):
        if not isinstance(command, dict) or set(command) != {"admission", "task", "start", "seq"}:
            return "unanswered", "not sent: not an admission command"
        body = json.dumps({key: command[key] for key in ("admission", "task", "start", "seq")}, sort_keys=True).encode()
        if len(body) > COMMAND_LIMIT:
            return "unanswered", "not sent: the command is longer than the app takes"
        return self.ask("POST", "/_control/admission", body, change=True)

    def ready(self):
        return self.ask("GET", "/_control/ready")

    # --- the task count ----------------------------------------------------------------------------------------------
    def scale_said(self, count, answer, failed):
        """The table of the contract's section 4 for ONE answer or error of UpdateService, in time or late."""
        cfg = self.cfg
        if failed is not None:                        # only the service's own refusal of THIS call says "not applied"
            return ("refused", error_code(failed)) if error_code(failed) in SCALE_REFUSED else ("unknown", said(failed))
        s = answer.get("service") if isinstance(answer, dict) else None
        if isinstance(s, dict) and (s.get("serviceArn"), s.get("clusterArn")) == (cfg["service_arn"], cfg["cluster_arn"]) and whole(s.get("desiredCount")) and s["desiredCount"] == count:
            return "accepted", f"the service answered with the desired count {count}"
        return "unknown", "the answer does not name this service with the count asked"

    def scale(self, count, op, epoch=None):
        """UpdateService with the cluster, the service and the count, once. The request is bound, before it is sent, to
        the owner's operation `op` and to its count: an answer that comes after this module went on without the call
        is that operation's receipt (late) and nobody else's. `epoch` is the owner's, as the step that asks read it:
        the worker writes it into the recovery copy of a terminal answer (noted)."""
        cfg = self.cfg
        if count not in (0, 1) or not whole(count):
            return "unsent", f"{count!r} is not a task count the owner asks"
        if not text(op):
            return "unsent", "the change is not bound to an operation of the owner"
        if self.outstanding():
            return "unsent", "an earlier change of this function has not returned"

        def receipt(answer, failed):
            outcome, detail = self.scale_said(count, answer, failed)
            return {"op": op, "kind": "scale", "outcome": outcome, "detail": detail} if outcome in ("accepted", "refused") else None
        wait = self.change_wait()                     # the remaining time, read immediately before the request
        if wait is None:
            return "unsent", "the invocation's time is too short for the change and its receipt"
        try:
            answer = within(wait, self.noted(lambda: self.ecs.update_service(cluster=cfg["cluster"], service=cfg["service"], desiredCount=count), receipt, epoch),
                            self.behind, receipt)
        except Unlogged:                              # its copy could not be written: never a refusal, never "no answer"
            raise
        except Exception as failed:  # noqa: BLE001 - classified by the table; a call left behind is unknown
            return self.scale_said(count, None, failed)
        return self.scale_said(count, answer, None)

    # --- what is wanted ----------------------------------------------------------------------------------------------
    def wanted(self):
        bad = self.owner.Unreadable
        answer = self.read("what is wanted", lambda: self.ddb.get_item(TableName=self.cfg["table"], Key=INTENT_KEY, ConsistentRead=True))
        try:
            item = {key: plain(value) for key, value in (answer.get("Item") or {}).items() if key != "pk"}
        except (ValueError, TypeError, AttributeError):
            raise bad("what is wanted did not read as an item") from None
        return wanted_of(item, self.clock(), bad)


class Names:
    """The name's side of origin_mover's env, which owner_store's MoverEnv asks: Route 53's listing at the name, the ONE
    request of a change, its status, and the hand-over's mark."""

    def __init__(self, world):
        self.world, self.zone, self.name = world, world.cfg["zone"], world.cfg["name"]

    def listing(self):
        """The record sets at the name, whole, from ONE answer (one answer is one view; pages could mix two)."""
        world, bad = self.world, self.world.mover.Unreadable
        answer = world.read("the name's record sets", lambda: world.r53.list_resource_record_sets(HostedZoneId=self.zone, StartRecordName=self.name, MaxItems=str(PAGE)), bad)
        page, truncated = answer.get("ResourceRecordSets"), answer.get("IsTruncated")
        if not isinstance(page, list) or not isinstance(truncated, bool) or not all(isinstance(s, dict) and isinstance(s.get("Name"), str) and isinstance(s.get("Type"), str) for s in page):
            raise bad("the listing did not read as record sets with a statement of its wholeness")
        here = [s for s in page if s["Name"] == self.name]
        if here != page[:len(here)]:
            raise bad("the listing gave the name's record sets out of order")
        if len(here) == len(page) and truncated:
            raise bad(f"the name holds more record sets than one answer gives ({len(here)}+)")
        return here

    def send_said(self, answer, failed):
        """What ONE answer or error of ChangeResourceRecordSets says, in time or late."""
        if failed is not None:                        # only Route 53's own refusal of THIS request says "not applied"
            return ("refused", error_code(failed)) if error_code(failed) in NAME_REFUSED else ("unknown", said(failed))
        info = answer.get("ChangeInfo") if isinstance(answer, dict) else None
        change = info.get("Id") if isinstance(info, dict) else None
        if isinstance(change, str) and CHANGE_ID.fullmatch(change):
            return "accepted", change
        return "unknown", "an answer without a change id"

    def send(self, batch, claim, epoch=None):
        """ONE ChangeResourceRecordSets: ("accepted", id) | ("refused", code) | ("unknown", why) | ("unsent", why). The
        request is bound, before it is sent, to the mover's `claim` (StepNames has checked that the batch is the one
        journalled for it): an answer that comes after this module went on without the call is that claim's receipt.
        `epoch` is the owner's, as the step that asks read it, for the recovery copy of a terminal answer (noted)."""
        world = self.world
        if not text(claim):
            return "unsent", "the change is not bound to a claim of the mover"
        if world.outstanding():
            return "unsent", "an earlier change of this function has not returned"

        def receipt(answer, failed):
            outcome, detail = self.send_said(answer, failed)
            return {"claim": claim, "outcome": outcome, "detail": detail} if outcome in ("accepted", "refused") else None
        wait = world.change_wait()                    # the remaining time, read immediately before the request
        if wait is None:
            return "unsent", "the invocation's time is too short for the change and its receipt"
        try:
            answer = within(wait, world.noted(lambda: world.r53.change_resource_record_sets(HostedZoneId=self.zone, ChangeBatch=batch), receipt, epoch),
                            world.behind, receipt)
        except Unlogged:                              # its copy could not be written: never a refusal, never "no answer"
            raise
        except Exception as failed:  # noqa: BLE001 - classified like an answer; a call left behind is unknown
            return self.send_said(None, failed)
        return self.send_said(answer, None)

    def change_status(self, change):
        try:
            info = self.world.awaited(READ_SECONDS, lambda: self.world.r53.get_change(Id=change))["ChangeInfo"]
        except Exception:  # noqa: BLE001 - not read: the mover waits and asks again
            return None
        bare = lambda value: value[len("/change/"):] if isinstance(value, str) and value.startswith("/change/") else value      # noqa: E731
        if not isinstance(info, dict) or not text(info.get("Id")) or bare(info["Id"]) != bare(change):
            return None                               # an answer about another change proves nothing of this one
        return info["Status"] if info.get("Status") in ("INSYNC", "PENDING") else None

    def mark_read(self):
        world, bad = self.world, self.world.mover.Unreadable
        try:
            answer = world.awaited(READ_SECONDS, lambda: world.ssm.get_parameter(Name=world.cfg["mark_param"]))
        except Exception as failed:  # noqa: BLE001
            if error_code(failed) == "ParameterNotFound":
                return None
            raise bad(f"the hand-over mark could not be read ({said(failed)})") from None
        parameter = answer.get("Parameter") if isinstance(answer, dict) else None
        value = parameter.get("Value") if isinstance(parameter, dict) else None
        if not text(value):
            raise bad("the hand-over mark did not read as a value")
        return value

    def new_id(self):
        return secrets.token_hex(16)

    def now(self):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.world.clock()))


class StepNames:
    """The name's side for ONE step, which owner_store's MoverEnv asks. The one request of a change is bound, before it
    is sent, to the claim THIS step journalled for exactly that batch; everything else is the world's Names."""

    def __init__(self, names):
        self.names, self.step, self.zone, self.name = names, None, names.zone, names.name

    def send(self, batch):
        journal = getattr(self.step, "journal", None)
        op = journal[1].get("open") if isinstance(journal, tuple) and isinstance(journal[1], dict) else None
        if not (isinstance(op, dict) and op.get("outcome") == "dispatching" and text(op.get("claim")) and isinstance(batch, dict)
                and op.get("batch") == batch and op["claim"] in str(batch.get("Comment"))):
            return "unsent", "the batch is not the one this step journalled for its open claim"
        return self.names.send(batch, op["claim"], (getattr(self.step, "state", None) or {}).get("epoch"))

    def __getattr__(self, name):
        if name in ("listing", "change_status", "mark_read", "new_id", "now"):
            return getattr(self.names, name)
        raise AttributeError(name)


class Env:
    """owner.step's env for ONE step: the state item through the store's Step, everything else through the world."""

    def __init__(self, world, step):
        self.world, self.item = world, step
        self.load, self.save = step.owner_load, step.owner_save
        self.wanted, self.gate, self.ready, self.now, self.new_id = world.wanted, world.gate, world.ready, world.now, world.new_id

    def scale(self, count):
        """The task count's ONE request, bound to the operation the owner journalled for it in this step: its id and
        its count, from the owner's state as this step last wrote it. Without such an operation nothing is sent."""
        op = (self.item.state or {}).get("open")
        if not (isinstance(op, dict) and op.get("kind") == "scale" and op.get("outcome") == "dispatching" and op.get("count") == count and text(op.get("id"))):
            return "unsent", "the owner's state as this step wrote it journals no such change of the task count"
        return self.world.scale(count, op["id"], (self.item.state or {}).get("epoch"))

    def service(self):
        """The tasks asked about are those of the owner's state as this step last read or wrote it."""
        state = self.item.state or {}
        affected = state.get("affected") or []
        if not isinstance(affected, list):
            raise self.world.owner.Unreadable("the owner's state names the tasks of its stop in another shape")
        return self.world.service(([state["task"]] if state.get("task") else []) + affected, self.item.deploy)

    def mover(self, want, receipt):
        return self.world.mover.step(self.item.mover_env(), want, receipt, proof="insync")
