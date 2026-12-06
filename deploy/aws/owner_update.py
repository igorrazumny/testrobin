"""REQ-594 step 6: make owner ARGS="--update [--target COMMIT] | --update-recover", new code for the LIVE owner's function.
Its contract is the step 6 adapter design, section 15 (v .22), with the owner's contract,
section 4c (v .15), and the wake commands' contract, section 9 (v .6).

What every send rests on, which sends nothing itself:
- the attempt's record (one file per attempt, each line fsynced before the action it names);
- the target and its package (a FIRST-PARENT commit of origin/main, or this checkout equal to origin/main; its five
  modules zipped deterministically);
- the configuration the operating model needs (A1 and A2);
- the protocol-rest predicate, written out in section 15;
- the target checks (i) to (iv), each run by deploy/aws/owner_update_check.py in a process of its own.
On these: run() (--update) and recover() (--update-recover), with Attempt, which takes an attempt from its freeze to
its end: the freeze, the install with its observed completion (v .23: the installed identity is the completion's,
never the install answer's), the barrier, the release and its test, the old-code path, and the check. Every send has
its own precondition, read fresh right before it; every end is exit 0, 1 or 2."""
import ast
import base64
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import time
import types
import uuid
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
LIFE = "deploy/aws/lifecycle"
RECORDS = Path.home() / ".testrobin" / "owner_updates"     # one file per attempt; never activation's record
BARRIER_SECONDS = 685              # 60 s of the maximum event age + 625 s of A2 (section 15, "The barrier")
ZIP_TIME = (1980, 1, 1, 0, 0, 0)   # a fixed time for every entry: the same modules give the same package
TIMEOUT, EVENT_AGE, RETRIES = 300, 60, 0


class Refused(Exception):
    """Nothing was sent: the command stops before its first send, saying why."""


def git(*args):
    """One git command in this repository: its output as bytes. A failure refuses: nothing has been sent."""
    run = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True)
    if run.returncode != 0:
        raise Refused(f"git {args[0]} failed: {run.stderr.decode(errors='replace').strip()[:200]}")
    return run.stdout


def target_commit(given, git=git):
    """The commit to install. This checkout, whose command runs, must be origin/main exactly and clean in every case
    (the update runs from a clean main by the Makefile). With --target, the package is that commit's, which must be on
    origin/main's FIRST-PARENT line (a released main state: a commit reachable only through a merged branch, a rejected
    head among them, is refused); without it, this checkout's."""
    main = git("rev-parse", "origin/main").decode().strip()
    if git("rev-parse", "HEAD").decode().strip() != main:
        raise Refused("this checkout is not origin/main: the update runs from a clean main")
    if git("status", "--porcelain").decode().strip():
        raise Refused("this checkout has changes: the update runs from a clean main")
    if given is None:
        return main
    commit = git("rev-parse", "--verify", f"{given}^{{commit}}").decode().strip()
    if commit not in git("rev-list", "--first-parent", main).decode().split():
        raise Refused(f"{given} is not on origin/main's first-parent line, so it is no released main state")
    return commit


def package(commit, modules, git=git):
    """(the zip's bytes, its CodeSha256 as Lambda says it, {module: bytes}) of the five modules at the commit. The zip is
    deterministic (sorted names, one fixed time, one mode): the same commit gives the same bytes on this machine."""
    files = {name: git("show", f"{commit}:{LIFE}/{name}") for name in modules}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=ZIP_TIME)
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, files[name])
    raw = buffer.getvalue()
    return raw, base64.b64encode(hashlib.sha256(raw).digest()).decode(), files


class Record:
    """The attempt's record: ~/.testrobin/owner_updates/<attempt>.jsonl. Each line is one complete JSON object, appended
    and fsynced (with its folder) through owner_cli.record_attempt BEFORE the action it names may follow."""

    def __init__(self, append, attempt=None, folder=None):
        self.append, self.attempt = append, attempt or uuid.uuid4().hex
        self.path = (folder or RECORDS) / f"{self.attempt}.jsonl"

    def line(self, kind, clock, **fields):
        self.append(dict(fields, kind=kind, attempt=self.attempt, at=clock()), self.path)

    @staticmethod
    def read(path):
        """Its lines, in order; a last line cut short (its append never finished) is no line."""
        lines = []
        for raw in Path(path).read_text().splitlines():
            try:
                lines.append(json.loads(raw))
            except ValueError:
                continue
        return lines


def configuration_problems(lam, function, empty_vpc):
    """Why the function is not the one the operating model holds for (A1, A2: on demand, without extensions, its
    timeout, its reservation of 1, no retry and a maximum event age of 60 s); empty when it is. One GetFunction answer is
    returned beside them: the install's baseline is read from that same answer."""
    answer = lam.get_function(FunctionName=function)
    conf, wrong = answer.get("Configuration") or {}, []
    if conf.get("Timeout") != TIMEOUT:
        wrong.append(f"its timeout reads {conf.get('Timeout')!r}, not {TIMEOUT} s")
    if conf.get("Runtime") != "python3.13" or conf.get("Architectures") != ["arm64"]:
        wrong.append("its runtime is not python3.13 on arm64 alone")
    if conf.get("Layers"):
        wrong.append("it carries a layer (code, or an extension, beside the package)")
    if conf.get("VpcConfig") is not None and not empty_vpc(conf["VpcConfig"]):
        wrong.append("it is attached to a VPC")
    log = conf.get("LoggingConfig") or {}
    if log.get("LogFormat") != "Text" or log.get("LogGroup") != f"/aws/lambda/{function}":
        wrong.append("its log is not its own log group in text form")
    if (conf.get("SnapStart") or {}).get("ApplyOn", "None") != "None":
        wrong.append("SnapStart is on")
    if lam.get_function_concurrency(FunctionName=function).get("ReservedConcurrentExecutions") != 1:
        wrong.append("its reserved concurrency is not 1")
    if lam.list_provisioned_concurrency_configs(FunctionName=function).get("ProvisionedConcurrencyConfigs"):
        wrong.append("it has provisioned concurrency")
    settings = lam.get_function_event_invoke_config(FunctionName=function)
    if settings.get("MaximumRetryAttempts") != RETRIES or settings.get("MaximumEventAgeInSeconds") != EVENT_AGE:
        wrong.append(f"its asynchronous settings are not {RETRIES} retries and a maximum event age of {EVENT_AGE} s")
    return wrong, answer


def declared_model(source):
    """The route model a target's owner.py declares, None when it declares none: code from before part 5 (the owner's
    contract 4b, "The update and the route"). The source is PARSED, never run: the model is declared only by
    ONE top-level statement `ROUTE_MODEL = "<text>"`, and by nothing else that binds that name anywhere in the module.
    A line in a docstring or a comment declares nothing; a second binding (a reassignment, an annotation, an import,
    a definition, a binding inside a block or a function), another value than a string literal, or source that does
    not parse is ambiguous and gives None."""
    try:
        tree = ast.parse(source or b"")
    except (SyntaxError, ValueError, UnicodeDecodeError, RecursionError, MemoryError):
        return None
    name = "ROUTE_MODEL"
    bindings = [node for node in ast.walk(tree) if (isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load))
                or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name)
                or (isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == name)
                or (isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names)
                or (isinstance(node, ast.arg) and node.arg == name)
                or (isinstance(node, ast.ExceptHandler) and node.name == name)
                or (isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == name)
                or (isinstance(node, ast.MatchMapping) and node.rest == name)]
    declared = [node for node in tree.body if isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name]
    if len(bindings) != 1 or len(declared) != 1 or declared[0].targets[0] is not bindings[0]:
        return None
    value = declared[0].value
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) and value.value else None


def rest_problems(state, want, form_problems, whole, text, owner, target_model):
    """Why the owner's state and what is wanted are not at PROTOCOL rest (section 15, written out, with the owner's
    contract 4b, "The update and the route", v .17); empty when they are. `form_problems` is owner_cli's check of every
    rendered member's form, the route's members included; the journal's whole-journal check is the caller's, with the
    mover's own unsound(). A route other than a QUIET alb (route alb with no route work) is admitted only when the
    target declares the route model of this code, `owner`'s ROUTE_MODEL; a malformed route state is never a quiet alb.
    The latest route intent must be none, or seen by its kind's watermark. Physical rest is not claimed."""
    wrong = list(form_problems(state))
    if not text(state.get("epoch")):
        wrong.append("its epoch is not a text")
    phase = state.get("phase")
    if phase not in ("awake", "asleep"):
        wrong.append(f"its phase {phase!r} is neither awake nor asleep")
    bound = [state.get(member) for member in ("task", "start", "definition", "address")]
    if phase == "awake" and not all(text(value) for value in bound):
        wrong.append("awake without a whole bound process")
    if phase == "asleep" and any(value is not None for value in bound):
        wrong.append("asleep with a bound process")
    wrong += [f"{member} is not null" for member in ("open", "held", "goal", "cycle", "deadline") if state.get(member) is not None]
    wrong += [f"{member} is not empty" for member in ("affected", "carried") if state.get(member) not in (None, [])]
    for member in ("sleep_seen", "back_seen", "seq_floor"):
        if member in state and not whole(state[member]):
            wrong.append(f"{member} is not a whole number")
    wake = state.get("wake")
    if not (isinstance(wake, dict) and whole(wake.get("pending")) and whole(wake.get("served"))):
        wrong.append("its wake is not a mapping of whole numbers")
    elif wake["pending"] != wake["served"]:
        wrong.append("a wake is latched and not yet served")
    try:
        routed = owner.route_state(state)            # absent members read as the migration says; a malformed one is a form problem above
    except owner.Unreadable:
        routed = None
        if not wrong:
            wrong.append("its route's members are malformed: no route model is read from it, and it is never a quiet alb")
    if routed is not None and (routed["route"] != "alb" or routed["route_work"] is not None) and target_model != owner.ROUTE_MODEL:
        wrong.append(f"its route is {routed['route']}" + (" with route work under way" if routed["route_work"] is not None else "")
                     + f": only a target that declares the route model {owner.ROUTE_MODEL} may take it over (this target declares {target_model or 'none'})")
    if not isinstance(state.get("done", []), list):
        wrong.append("its done is not a list")
    if wrong:
        return wrong
    pending = wake["pending"]
    if want.get("wake", 0) > pending:
        wrong.append("a wake is asked and not yet latched")
    if want.get("sleep", 0) > state.get("sleep_seen", 0):
        wrong.append("a sleep is asked and not yet seen")
    route = want.get("route")
    if route is not None and route["seq"] > int(routed.get(owner.WATERMARKS[route["kind"]]) or 0):
        wrong.append(f"the route intent {route['kind']} {route['seq']} is not yet seen by its watermark: it is not \"nothing wanted\"")
    return wrong


# --- the freeze and the release: the owner's contract, section 4c ---------------------------------------------------

def texts(item):
    """(owner text, owner version, journal text, journal version) of the item as DynamoDB answered it, exactly; None
    when any of the four is not there or not of its type: then no condition can be written on it."""
    try:
        return item["owner"]["S"], int(item["owner_version"]["N"]), item["origin_journal"]["S"], int(item["origin_version"]["N"])
    except (KeyError, TypeError, ValueError):
        return None


def frozen_text(owner_text, attempt, target, at):
    """The owner's text with phase "updating" and the one member `updating` {from, attempt, target, at}; every other
    member exactly as read."""
    state = json.loads(owner_text)
    return json.dumps(dict(state, phase="updating", updating={"from": state.get("phase"), "attempt": attempt, "target": target, "at": at}),
                      sort_keys=True)


def freeze_request(table, key, read, frozen):
    """Write 1: conditional on both versions and both texts exactly as read; both versions + 1; the journal's text kept."""
    owner, version, journal, jversion = read
    return dict(TableName=table, Key=key, UpdateExpression="SET #o = :new, #ov = :ov1, #jv = :jv1",
                ConditionExpression="#o = :o AND #ov = :ov AND #j = :j AND #jv = :jv",
                ExpressionAttributeNames={"#o": "owner", "#ov": "owner_version", "#j": "origin_journal", "#jv": "origin_version"},
                ExpressionAttributeValues={":o": {"S": owner}, ":ov": {"N": str(version)}, ":j": {"S": journal}, ":jv": {"N": str(jversion)},
                                           ":new": {"S": frozen}, ":ov1": {"N": str(version + 1)}, ":jv1": {"N": str(jversion + 1)}},
                ReturnValues="NONE")


def release_request(table, key, read, frozen):
    """Write 2: conditional on the frozen versions, the frozen owner's text and the journal's text exactly; both versions
    + 1 again; the owner's text back to the state read before the freeze, its own JSON."""
    owner, version, journal, jversion = read
    return dict(TableName=table, Key=key, UpdateExpression="SET #o = :old, #ov = :ov2, #jv = :jv2",
                ConditionExpression="#o = :f AND #ov = :ov1 AND #j = :j AND #jv = :jv1",
                ExpressionAttributeNames={"#o": "owner", "#ov": "owner_version", "#j": "origin_journal", "#jv": "origin_version"},
                ExpressionAttributeValues={":f": {"S": frozen}, ":ov1": {"N": str(version + 1)}, ":j": {"S": journal}, ":jv1": {"N": str(jversion + 1)},
                                           ":old": {"S": owner}, ":ov2": {"N": str(version + 2)}, ":jv2": {"N": str(jversion + 2)}},
                ReturnValues="NONE")


def send(ddb, request, code_of, conflict):
    """ONE conditional UpdateItem: "ok" | "conflict" (its condition failed: not applied) | "unknown" (it may have been)."""
    try:
        ddb.update_item(**request)
    except Exception as failed:  # noqa: BLE001 - only the service's own failed condition says "not applied"
        return "conflict" if code_of(failed) == conflict else "unknown"
    return "ok"


def frozen_by(current, read, frozen):
    """Whether the item reads frozen EXACTLY as this attempt writes it (write 1 applied, nothing after it)."""
    return current == (frozen, read[1] + 1, read[2], read[3] + 1)


def released_by(current, read, frozen, attempt, epoch, coherent):
    """Release test (b): ONE coherent activation (`coherent`, the store's own reading of the same item) of the SAME
    epoch, BOTH versions at least the frozen ones + 1, and no `updating` of this attempt. The permitted writers make the
    first such state this attempt's release, whatever the target did after it (the owner's contract, 4c)."""
    if current is None or not coherent:
        return False
    owner, version, _, jversion = current
    try:
        state = json.loads(owner)
    except ValueError:
        return False
    mine = isinstance(state.get("updating"), dict) and state["updating"].get("attempt") == attempt
    return (state.get("epoch") == epoch and state.get("phase") != "updating" and not mine
            and version >= read[1] + 2 and jversion >= read[3] + 2)


# --- the install (B) and the barrier (A) ------------------------------------------------------------------------------

MODEL_FIELDS = ("Timeout", "Runtime", "Architectures", "Handler", "Role", "MemorySize", "Environment", "Layers", "VpcConfig", "LoggingConfig", "SnapStart")


def identity(answer):
    """(RevisionId, CodeSha256, LastUpdateStatus) of one GetFunction answer."""
    conf = answer.get("Configuration") or {}
    return conf.get("RevisionId"), conf.get("CodeSha256"), conf.get("LastUpdateStatus")


def meaningful(revision, sha):
    """Whether an identity is a meaningful value (v .24): a RevisionId of non-empty text, and a CodeSha256 that
    decodes strictly from base64 to exactly 32 bytes in its canonical encoding."""
    if not (isinstance(revision, str) and revision and isinstance(sha, str)):
        return False
    try:
        raw = base64.b64decode(sha, validate=True)
    except ValueError:
        return False
    return len(raw) == 32 and base64.b64encode(raw).decode() == sha


def modules_problem(raw, code_sha, files):
    """Why the downloaded package is not exactly the target's five modules; None when it is: verified against the hash
    of the SAME answer, then read entry by entry against the target's bytes, never extracted or executed."""
    if raw is None:
        return "the package could not be downloaded"
    if base64.b64encode(hashlib.sha256(raw).digest()).decode() != code_sha:
        return "the package downloaded is not the one the function names by its hash"
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            names = archive.namelist()
            if sorted(names) != sorted(files) or len(names) != len(set(names)):
                return f"the package holds {sorted(names)}, not exactly the target's modules"
            for name, data in files.items():
                if archive.read(name) != data:
                    return f"the package's {name} is not the target's"
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError, KeyError, EOFError, RuntimeError) as failed:
        return f"the package does not read as a zip ({type(failed).__name__})"
    return None


def installed_problem(answer, before, target_sha, files, fetch):
    """Why ONE GetFunction answer is not positive evidence that the target is installed; None when it is: the target's
    CodeSha256, LastUpdateStatus Successful, the configuration the model needs as it was before, and the module bytes
    downloaded and equal to the target's. The old hash alone proves nothing (an install can land late)."""
    revision, sha, status = identity(answer)
    if sha != target_sha:
        return "the function does not name the target's package"
    if status != "Successful":
        return f"the update reads {status!r}, not Successful"
    conf = answer.get("Configuration") or {}
    changed = [field for field in MODEL_FIELDS if conf.get(field) != (before.get("Configuration") or {}).get(field)]
    if changed:
        return f"the configuration changed: {', '.join(changed)}"
    location = (answer.get("Code") or {}).get("Location")
    try:
        raw = fetch(location) if location else None
    except Exception as failed:  # noqa: BLE001 - the address is never said: only what kind of failure it was
        return f"the package could not be downloaded ({type(failed).__name__})"
    return modules_problem(raw, sha, files)


def barrier(observed_at, monotonic, sleep, seconds=BARRIER_SECONDS):
    """Wait until `seconds` have passed since `observed_at` (T_c) on THIS process's monotonic clock. A restart never
    resumes it: the recovering process observes the completion afresh and waits the whole length again."""
    while True:
        left = observed_at + seconds - monotonic()
        if left <= 0:
            return
        sleep(min(left, 30.0))


# --- one executor per attempt (v .24), and the records on this machine --------------------------------------

TERMINAL = ("begin", "done", "unfrozen-old", "freeze-refused")      # a record whose last line is one of these is finished


class Busy(Exception):
    """Another process holds the attempt's lock: nothing was sent and nothing written."""


def hold(folder, attempt, now):
    """Take the attempt's exclusive kernel lock and keep it: the open descriptor, which the caller closes at its end
    (and the kernel on any exit). The file is created once and never removed, recreated or truncated BEFORE the lock
    is taken; the holder's pid and time are written after it, as advice only. Busy when another process holds it."""
    import fcntl
    import os
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / f"{attempt}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        said = os.pread(fd, 200, 0).decode(errors="replace").strip()
        os.close(fd)
        raise Busy(f"another process holds the update attempt {attempt} ({said or 'it has not said who it is'})") from None
    os.ftruncate(fd, 0)
    os.pwrite(fd, f"pid {os.getpid()} since {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now()))}\n".encode(), 0)
    return fd


def release_hold(fd):
    import os
    if fd is not None:
        os.close(fd)


def records(folder=None):
    """{attempt: its whole lines} of every record on this machine (a cut last line is no line)."""
    found = {}
    for path in sorted((folder or RECORDS).glob("*.jsonl")):
        found[path.stem] = Record.read(path)
    return found


# --- the target checks (C): each in a process of its own ----------------------------------------------------------------

CHECK = HERE / "owner_update_check.py"
CHECKS = ("handler", "step", "read", "rest")   # (i) to (iv), as section 15 numbers them
CHECK_SECONDS = 120


def target_checks(files, data, python=None, timeout=CHECK_SECONDS):
    """Every way the target fails a check of (i) to (iv); empty when it passes all four. Each runs in a process of its
    own (python -I -B, the target's five modules first on its path, none of this checkout's), so that the target's own
    code is judged and nothing of it mixes with this command's modules. A check that writes no verdict has failed."""
    problems = []
    with tempfile.TemporaryDirectory(prefix="owner-update-") as folder:
        target, given = Path(folder, "target"), Path(folder, "input.json")
        target.mkdir()
        for name, raw in files.items():
            (target / name).write_bytes(raw)
        given.write_text(json.dumps(data, sort_keys=True))
        for check in CHECKS:
            verdict = Path(folder, f"{check}.json")
            try:
                ran = subprocess.run([python or sys.executable, "-I", "-B", str(CHECK), str(target), check, str(given), str(verdict)],
                                     capture_output=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                problems.append(f"({check}) did not end within {timeout} s")
                continue
            try:
                said = json.loads(verdict.read_text())
            except (OSError, ValueError):
                problems.append(f"({check}) wrote no verdict (exit {ran.returncode}): {ran.stderr.decode(errors='replace').strip()[-300:]}")
                continue
            if said.get("ok") is not True:
                problems.append(f"({check}) {said.get('why')}" + (f"; traps: {', '.join(map(str, said['traps']))}" if said.get("traps") else ""))
    return problems


# --- before anything is sent ------------------------------------------------------------------------------------------

class Seen:
    """The DynamoDB client, keeping the item its last read answered: the four texts are taken from the SAME answer as
    the store's own reading of the item as one activation."""

    def __init__(self, ddb):
        self.ddb, self.item, self.answered = ddb, None, False

    def get_item(self, **asked):
        self.item, self.answered = None, False
        answer = self.ddb.get_item(**asked)
        self.item, self.answered = (answer.get("Item") if isinstance(answer, dict) else None), isinstance(answer, dict)
        return answer


def error_of(failed):
    """(the service's error code, its HTTP status) of a client's error; (its type's name, None) for anything else."""
    response = getattr(failed, "response", None)
    if not isinstance(response, dict):
        return type(failed).__name__, None
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return (response.get("Error") or {}).get("Code") or type(failed).__name__, status if isinstance(status, int) else None


def updaters(region):
    """This command's clients: one attempt each, bounded socket times, the package's upload included."""
    import boto3
    from botocore.config import Config
    once = Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=60)
    return {name: boto3.client(name, region_name=region, config=once) for name in ("dynamodb", "lambda", "sts", "route53")}


def section_two(cli, clients, conf, run):
    """(the account, every way the function is not exactly what section 2 sets up for this account and its one public
    zone; v .24), compared with owner_cli's own values, never with values taken from the configuration. A run
    needs State Active and LastUpdateStatus Successful; a recovery leaves LastUpdateStatus to its attempt's phase."""
    try:
        account, zone = cli.identity(clients)
    except cli.Refused as refused:
        raise Refused(str(refused)) from None
    want = cli.expected(account, zone)
    if not run:
        want = {key: value for key, value in want.items() if key != "LastUpdateStatus"}
    return account, cli.setup_problems(conf, want)


def prepare(target, cli, clients, git, now, attempt=None):
    """Everything section 15 checks before anything is sent, but the target checks: (the attempt's facts, the target
    checks' input). Refused with every reason it may not go on."""
    commit = target_commit(target, git)
    raw, sha, files = package(commit, cli.MODULES, git)
    lam, ddb = clients["lambda"], clients["dynamodb"]
    try:
        wrong, before = configuration_problems(lam, cli.FUNCTION, cli.empty_vpc)
    except Exception as failed:  # noqa: BLE001 - not read: nothing is concluded and nothing is sent
        raise Refused(f"the function's configuration could not be read ({error_of(failed)[0]})") from None
    conf = before.get("Configuration") or {}
    revision, current, _ = identity(before)
    if not meaningful(revision, current):                 # before any other read (v .24)
        raise Refused("the function's RevisionId or CodeSha256 is no meaningful value: there is no identity to bind the install to")
    account, problems = section_two(cli, clients, conf, run=True)
    wrong += problems
    if current == sha:
        wrong.append("the function already runs this package")
    if wrong:
        raise Refused("; ".join(wrong))
    store, seen = cli.load("owner_store"), Seen(ddb)
    try:
        (version, state), (jversion, journal) = store.Step(seen, cli.TABLE, None, cli.load("owner"), cli.load("origin_mover")).read()
    except store.Problem as problem:
        raise Refused(f"the lifecycle's state item: {problem}") from None
    read = texts(seen.item or {})
    if state is None or read is None:
        raise Refused("no owner is active on the item: make setup-owner gives an inactive owner its code")
    if (json.loads(read[0]), read[1], json.loads(read[2]), read[3]) != (state, version, journal, jversion):
        raise Refused("the item's texts and the store's reading of them differ")
    if state.get("phase") == "updating":
        raise Refused(f"the owner is frozen by the update attempt {(state.get('updating') or {}).get('attempt')}: "
                      "make owner ARGS=--update-recover takes that attempt to its end")
    env = (conf.get("Environment") or {}).get("Variables") or {}
    why = cli.load("origin_mover").unsound(types.SimpleNamespace(zone=env.get("ORIGIN_ZONE_ID"), name=env.get("ORIGIN_NAME")), jversion, journal)
    if why or journal.get("open") is not None:
        raise Refused(f"the name's journal is not at rest: {why or 'a change of the name is open'}")
    world = cli.load("owner_world")
    try:
        intent = ddb.get_item(TableName=cli.TABLE, Key=cli.INTENT_KEY, ConsistentRead=True).get("Item") or {}
        want = world.wanted_of({key: world.plain(value) for key, value in intent.items() if key != "pk"}, now(), Refused)
    except Refused:
        raise
    except Exception as failed:  # noqa: BLE001 - never taken for "nothing wanted"
        raise Refused(f"what is wanted could not be read ({error_of(failed)[0]})") from None
    wrong = rest_problems(state, want, cli.form_problems, cli.whole, cli.text, cli.load("owner"), declared_model(files.get("owner.py")))
    if wrong:
        raise Refused("the owner is not at protocol rest: " + "; ".join(wrong))
    attempt = attempt or uuid.uuid4().hex
    frozen = frozen_text(read[0], attempt, sha, now())
    item = seen.item

    def at(owner, step):
        return dict(item, owner={"S": owner}, owner_version={"N": str(read[1] + step)}, origin_version={"N": str(read[3] + step)})
    data = {"frozen_item": at(frozen, 1), "restored_item": at(read[0], 2), "state": state, "journal": journal, "versions": [version, jversion],
            "intent_item": intent, "environment": env, "table": cli.TABLE, "handler": conf.get("Handler"),
            "receipt": {"op": attempt, "kind": "scale", "outcome": "accepted", "detail": "the update's target check; nothing was sent"}}
    facts = {"attempt": attempt, "commit": commit, "sha": sha, "raw": raw, "files": files, "baseline": (revision, current), "account": account,
             "config": {field: conf.get(field) for field in MODEL_FIELDS}, "read": read, "frozen": frozen}
    return facts, data


# --- one attempt, from its freeze to its end ------------------------------------------------------------------------

INSTALL_POLL, INSTALL_BUDGET = 5.0, 300.0      # GetFunction every 5 s while the update reads InProgress; an ADMISSION budget
SENDS = 3                                      # the same conditional write, or the bound install, at most this often
PRECONDITION = "PreconditionFailedException"   # Lambda's answer to an update bound to a revision that is no longer current


class Unrecorded(Exception):
    """A line of the record could not be written: the action it names is not taken."""


class Attempt:
    """One attempt from its freeze on, run (from `frozen`) or recovered (from its record's last line). Every send has
    its own precondition, read fresh right before it, and every end is exit 0, 1 or 2 (section 15)."""

    def __init__(self, cli, clients, record, facts, now, monotonic, sleep, fetch, invoke):
        self.cli, self.ddb, self.lam, self.record = cli, clients["dynamodb"], clients["lambda"], record
        self.now, self.monotonic, self.sleep, self.fetch, self.invoke = now, monotonic, sleep, fetch, invoke
        self.commit, self.sha, self.raw, self.files = facts["commit"], facts["sha"], facts["raw"], facts["files"]
        self.baseline, self.config, self.read, self.frozen = facts["baseline"], facts["config"], facts["read"], facts["frozen"]
        self.installed, self.t_c = facts.get("installed"), None            # the observed completion's (RevisionId, CodeSha256); T_c
        self.found_install = facts.get("found_install", False)              # an `install` line was there when this executor took the attempt
        self.epoch = json.loads(self.read[0]).get("epoch")
        store = cli.load("owner_store")
        self.key, self.code_of, self.conflict = store.KEY, store.code_of, store.CONFLICT

    def line(self, kind, **fields):
        try:
            self.record.line(kind, self.now, **fields)
        except OSError as failed:
            raise Unrecorded(f"the record's line {kind!r} could not be written ({type(failed).__name__}): its action is not taken") from None

    def stop(self, why):
        self.cli.say(f"UNRESOLVED (exit 2): {why}. Nothing more is sent; make owner ARGS=--update-recover reads the record and the world")
        return 2

    def item(self):
        """ONE fresh strongly consistent read of `app`: (its four texts, None when not read; whether the store reads it
        as ONE activation)."""
        store, seen = self.cli.load("owner_store"), Seen(self.ddb)
        try:
            (_, state), _ = store.Step(seen, self.cli.TABLE, None, self.cli.load("owner"), self.cli.load("origin_mover")).read()
            coherent = state is not None
        except store.Problem:
            coherent = False
        return (texts(seen.item) if seen.answered and seen.item else None), coherent

    def function(self):
        """ONE GetFunction answer; None when it could not be read (never taken for any state of the function)."""
        try:
            answer = self.lam.get_function(FunctionName=self.cli.FUNCTION)
        except Exception:  # noqa: BLE001
            return None
        return answer if isinstance(answer, dict) else None

    # --- the freeze ---------------------------------------------------------------------------------------------------
    def freeze(self, resume):
        """'frozen' | 'never' (the condition of its FIRST send failed: an answer, so never frozen) | 'unresolved'. The
        SAME conditional write, at most SENDS times, while the item reads exactly as at `begin`; a lost answer is
        settled by a read. Recovery from the `freeze` line reads first."""
        request, unknown = freeze_request(self.cli.TABLE, self.key, self.read, self.frozen), resume
        if resume:
            current, _ = self.item()
            if frozen_by(current, self.read, self.frozen):
                return "frozen"
            if current != self.read:
                return "unresolved"
        for _ in range(SENDS):
            said = send(self.ddb, request, self.code_of, self.conflict)
            if said == "conflict" and not unknown:
                return "never"
            unknown = unknown or said == "unknown"
            current, _ = self.item()
            if frozen_by(current, self.read, self.frozen):
                return "frozen"
            if said == "ok" or current != self.read:     # answered and not read back as written, or the item moved
                return "unresolved"
        return "unresolved"

    # --- the install (B) ------------------------------------------------------------------------------------------------
    def send_code(self, revision):
        """ONE UpdateFunctionCode of the target's package bound to `revision`: ("answered", None) | ("precondition",
        code) | ("refused", code), Lambda's own 4xx, a definitive refusal | ("unknown", why): it may have been applied."""
        try:
            answer = self.lam.update_function_code(FunctionName=self.cli.FUNCTION, ZipFile=self.raw, RevisionId=revision, Publish=False)
        except Exception as failed:  # noqa: BLE001 - classified by the service's own answer; anything else is unknown
            code, status = error_of(failed)
            if code == PRECONDITION:
                return "precondition", code
            return ("refused", code) if status is not None and 400 <= status < 500 else ("unknown", code)
        return ("answered", None) if isinstance(answer, dict) else ("unknown", "an answer that is no mapping")

    def install(self, sent):
        """("installed", None) | ("refused", code): a definitive refusal of the FIRST send with no earlier unknown one,
        the old-code path | ("unresolved", why). `sent`: an earlier send of this attempt may have gone (its line is
        there). The baseline is never read anew to make a send pass."""
        for _ in range(SENDS):
            got = self.function()
            if got is None:
                return "unresolved", "the function could not be read"
            revision, sha, status = identity(got)
            if sent and sha == self.sha:                     # an earlier send of this attempt: its completion, positive evidence only
                return self.completion()
            if (revision, sha) != tuple(self.baseline) or status != "Successful":
                return "unresolved", f"the function reads revision {revision} with {sha} ({status}): neither the baseline nor this attempt's target"
            current, _ = self.item()
            if not frozen_by(current, self.read, self.frozen):
                return "unresolved", "the item is not frozen exactly by this attempt; nothing is installed"
            self.line("install", revision=revision)
            said, code = self.send_code(revision)
            if said in ("answered", "precondition"):     # the answer proves nothing of the completion (v .23)
                return self.completion()
            if said == "refused":
                return ("refused", code) if not sent else ("unresolved", f"a resend of the install was refused ({code}) after a send whose outcome is not known")
            sent = True                                  # not known: read again; the baseline gets the bound request again
        return "unresolved", f"the install was sent {SENDS} times without an outcome"

    def completion(self, expected=None):
        """The completion of this attempt's install as THIS process observes it: GetFunction while the update reads
        InProgress with the target's hash, every INSTALL_POLL s, within INSTALL_BUDGET s checked before each read, the
        download and each wait. The first answer that is the whole positive evidence with a revision other than the
        baseline (and the recorded one, when `expected`) is T_c, taken after the evidence, and gives the installed
        identity: never the install answer's revision, and never a demand that it differ from it (v .23)."""
        end = self.monotonic() + INSTALL_BUDGET
        while True:
            if self.monotonic() >= end:
                return "unresolved", f"the update was not observed complete within {INSTALL_BUDGET:g} s"
            got = self.function()
            revision, sha, status = identity(got) if got is not None else (None, None, None)
            if got is not None and meaningful(revision, sha):    # an answer without a meaningful identity is no evidence (v .24)
                if sha != self.sha:
                    return "unresolved", "the function does not name this attempt's target"
                if status == "Successful":
                    if self.monotonic() >= end:
                        return "unresolved", f"the update was not proved within {INSTALL_BUDGET:g} s"
                    problem = installed_problem(got, {"Configuration": self.config}, self.sha, self.files, self.fetch)
                    if problem is None and revision == self.baseline[0]:
                        problem = "it reads the bound baseline's revision"
                    if problem is None and expected is not None and revision != expected:
                        problem = f"its revision {revision} is not the recorded installed one, {expected}"
                    if problem:
                        return "unresolved", f"the install is not proved: {problem}"
                    self.t_c, self.installed = self.monotonic(), (revision, sha)
                    return "installed", None
                if status != "InProgress":
                    return "unresolved", f"the update reads {status!r}: after a send, only positive evidence counts"
            if self.monotonic() >= end:
                return "unresolved", f"the update was not observed complete within {INSTALL_BUDGET:g} s"
            self.sleep(INSTALL_POLL)

    def identity_problem(self, old):
        """Why the function does not read as the identity a release rests on, the installed one or, on the old-code
        path, the baseline; None when it does."""
        got, want = self.function(), (tuple(self.baseline) if old else self.installed)
        if got is None:
            return "the function could not be read"
        revision, sha, status = identity(got)
        if not meaningful(revision, sha) or not meaningful(*want):
            return "an identity is no meaningful value: nothing is released on it"
        if (revision, sha, status) != (want[0], want[1], "Successful"):
            return f"the function reads revision {revision} with {sha} ({status}), not {want[0]} with {want[1]}: another change intervened"
        return None

    # --- the release (D) ------------------------------------------------------------------------------------------------
    def release(self, send_first, old):
        """The release and its test, which decides whatever a send answered: (a) frozen exactly by this attempt: the
        same release again, only after the identity reads unchanged; (b) released (released_by): terminal; (c)
        anything else: exit 2 with what was read, never said as "still frozen"."""
        request = release_request(self.cli.TABLE, self.key, self.read, self.frozen)
        if send_first:
            send(self.ddb, request, self.code_of, self.conflict)
        for tries in range(SENDS + 1):
            current, coherent = self.item()
            if released_by(current, self.read, self.frozen, self.record.attempt, self.epoch, coherent):
                return "released", None
            if not frozen_by(current, self.read, self.frozen):
                return "unresolved", ("the item could not be read after the release; the owner may already be running" if current is None else
                                      f"after the release the item reads owner_version {current[1]} and origin_version {current[3]}, "
                                      f"{'as one activation' if coherent else 'NOT as one activation'}: neither frozen by this attempt nor its release; the owner may already be running")
            if tries == SENDS:
                break
            problem = self.identity_problem(old)
            if problem:
                return "unresolved", f"the item reads frozen by this attempt, and the release is not sent again: {problem}"
            send(self.ddb, request, self.code_of, self.conflict)
        return "unresolved", "the item still reads frozen by this attempt after the release was sent again"

    # --- the order, from a line ------------------------------------------------------------------------------------
    def onwards(self, last):
        """From the record's last line (a run comes in at `frozen`) to the attempt's end, by section 15's table."""
        try:
            return self.rows(last)
        except Unrecorded as unrecorded:
            return self.stop(str(unrecorded))

    def rows(self, last):
        if last in ("install-refused", "unfreeze-old"):
            return self.old_code(last)
        if last not in ("frozen", "install", "installed", "unfreeze"):
            return self.stop(f"the record's last line {last!r} fits no row; nothing was sent")
        if last in ("frozen", "install"):
            outcome, why = self.install(sent=self.found_install)      # the history as found under the lock (v .24)
            if outcome == "refused":
                self.line("install-refused", code=why)
                return self.old_code("install-refused")
            if outcome != "installed":
                return self.stop(f"the owner stays frozen: {why}")
            self.line("installed", revision=self.installed[0], sha=self.installed[1])
        elif last == "installed":                         # observed afresh against the recorded identity
            outcome, why = self.completion(expected=self.installed[0])
            if outcome != "installed":
                return self.stop(f"the owner stays frozen: {why}")
        if last in ("frozen", "install", "installed"):
            self.cli.say(f"installed: revision {self.installed[0]} ({self.installed[1]}); the owner stays frozen {BARRIER_SECONDS} s from now (the barrier)")
            barrier(self.t_c, self.monotonic, self.sleep)
            problem = self.identity_problem(old=False)
            if problem:
                return self.stop(f"the owner stays frozen: {problem}")
            self.line("unfreeze")                         # the durable record that the whole barrier and this check were done
        if last in ("frozen", "install", "installed", "unfreeze"):
            outcome, why = self.release(send_first=last != "unfreeze", old=False)
            if outcome != "released":
                return self.stop(why)
            self.line("released")
        return observe(self.cli, self.record, self.now, self.invoke, f"target {self.commit} ({self.sha}), revision {self.installed[0]}")

    def old_code(self, last):
        """The old-code path: the baseline confirmed, then the release (write 2) and its test with the old code
        expected; exit 1. No barrier: the code that runs is the code that ran before the freeze."""
        problem = self.identity_problem(old=True)
        if problem:
            return self.stop(f"the owner stays frozen: {problem}")
        if last == "install-refused":
            self.line("unfreeze-old")
        outcome, why = self.release(send_first=last == "install-refused", old=True)
        if outcome != "released":
            return self.stop(why)
        self.line("unfrozen-old")
        self.cli.say("NOT INSTALLED (exit 1): the install was refused; the owner is released and runs the code it ran before")
        return 1


def observe(cli, record, now, invoke, what):
    """The check after an established release, as an observation: its `check` line BEFORE its one invoke (a recovery
    that finds `check` without `done` does not invoke again), the answer reported as it is, then `done`. Exit 0
    whatever it says: the release is established, and the check is never part of success."""
    try:
        record.line("check", now)
    except OSError as failed:
        cli.say(f"INSTALLED AND RELEASED (exit 0): {what}; the check is not made, its line could not be written ({type(failed).__name__})")
        return 0
    said = invoke()
    try:
        record.line("done", now, check=said)
    except OSError as failed:
        said += f" (its done line could not be written: {type(failed).__name__})"
    cli.say(f"INSTALLED AND RELEASED (exit 0): {what}; the check: {said}")
    return 0


def check_invoke(cli):
    """The check's ONE synchronous invoke after the release, its answer in words: progressing, at rest, or inconclusive.
    It is never part of success."""
    try:
        got = cli.invoker().invoke(FunctionName=cli.FUNCTION, InvocationType="RequestResponse", Payload=b"{}")
    except Exception as failed:  # noqa: BLE001 - said as it is
        code, _ = error_of(failed)
        return ("throttled: a scheduled run holds the one reservation; inconclusive" if code == "TooManyRequestsException"
                else f"not answered ({code}); inconclusive")
    try:
        answer = json.loads(got["Payload"].read())
    except Exception:  # noqa: BLE001
        answer = None
    if got.get("FunctionError"):
        return f"the function failed ({got['FunctionError']})"
    if not isinstance(answer, dict):
        return "an answer that does not read; inconclusive"
    return f"state {answer.get('state')!r} in phase {answer.get('phase')!r} after {answer.get('steps')} step(s): {answer.get('text')}"


# --- the two commands ---------------------------------------------------------------------------------------------------

def run(target, cli, clients=None, git=git, folder=None, now=time.time, monotonic=time.monotonic, sleep=time.sleep,
        fetch=None, checks=None, invoke=None, attempt=None):
    """make owner ARGS="--update [--target COMMIT]" (section 15). 0: installed and released; 1: no update (refused with
    nothing sent, never frozen, or the old-code path); 2: unresolved (make owner ARGS=--update-recover). The attempt's
    id is allocated first and its lock taken before any read; the lock is held to the end (v .24)."""
    attempt = attempt or uuid.uuid4().hex
    try:
        lock = hold(folder or RECORDS, attempt, now)
    except (Busy, OSError) as failed:
        cli.say(f"REFUSED, nothing was sent: {failed if isinstance(failed, Busy) else 'the attempt lock could not be taken (' + type(failed).__name__ + ')'}")
        return 1
    try:
        return executed(target, cli, clients, git, folder, now, monotonic, sleep, fetch, checks, invoke, attempt)
    finally:
        release_hold(lock)


def executed(target, cli, clients, git, folder, now, monotonic, sleep, fetch, checks, invoke, attempt):
    """run()'s body, under its attempt's lock."""
    try:
        clients = clients or updaters(cli.REGION)
        facts, data = prepare(target, cli, clients, git, now, attempt)
        problems = (checks or target_checks)(facts["files"], data)
        if problems:
            raise Refused("the target checks refuse it: " + "; ".join(problems))
    except Refused as refused:
        cli.say(f"REFUSED, nothing was sent: {refused}")
        return 1
    record = Record(cli.record_attempt, facts["attempt"], folder)
    item = {"owner": facts["read"][0], "owner_version": facts["read"][1], "journal": facts["read"][2], "origin_version": facts["read"][3]}
    try:
        record.line("begin", now, target=facts["commit"], package=facts["sha"], baseline={"revision": facts["baseline"][0], "sha": facts["baseline"][1]},
                    config=facts["config"], item=item, account=facts["account"], function=cli.FUNCTION, region=cli.REGION, table=cli.TABLE)
        record.line("freeze", now, frozen=facts["frozen"])
    except OSError as failed:
        cli.say(f"REFUSED, nothing was sent: the attempt's record could not be written durably ({type(failed).__name__})")
        return 1
    cli.say(f"attempt {record.attempt}: target {facts['commit']} ({facts['sha']}); the checks passed; freezing the owner")
    machine = Attempt(cli, clients, record, facts, now, monotonic, sleep, fetch or cli.download, invoke or (lambda: check_invoke(cli)))
    frozen = machine.freeze(resume=False)
    if frozen == "never":                                  # an answer: never frozen; the terminal line (v .24)
        try:
            record.line("freeze-refused", now)
            noted = ""
        except OSError as failed:
            noted = f" (its terminal line could not be written: {type(failed).__name__})"
        cli.say("NOT FROZEN (exit 1): the item changed between its reading and the freeze, whose condition refused it; nothing was "
                f"frozen or installed; run it again{noted}")
        return 1
    if frozen != "frozen":
        return machine.stop("the freeze is not confirmed: the item does not read back exactly as this attempt writes it")
    try:
        machine.line("frozen")
    except Unrecorded as unrecorded:
        return machine.stop(str(unrecorded))
    return machine.onwards("frozen")


def holder_state(cli, ddb):
    """The owner's state on the item by the store's own reading: a POSITIVE, coherent reading (None: no owner), or
    Refused. An item that cannot be read is never taken for one that is not frozen (v .24)."""
    store = cli.load("owner_store")
    try:
        (_, state), _ = store.Step(ddb, cli.TABLE, None, cli.load("owner"), cli.load("origin_mover")).read()
    except store.Problem as problem:
        raise Refused(f"the lifecycle's state item does not read as one activation or none ({problem})") from None
    return state


def holder_of(state):
    """The attempt that holds the freeze, or None when the state is not frozen."""
    if state is not None and state.get("phase") == "updating":
        return (state.get("updating") or {}).get("attempt") or "an attempt that does not name itself"
    return None


def select(cli, ddb, folder, named):
    """The CANDIDATE attempt to recover (v .24), never by wall time: the item's freeze holder; else the attempt
    named; else the ONE record on this machine whose last line is not terminal; None when there is none. Refused
    when the item cannot be read, a name contradicts the holder, the holder's record is not here, or several records
    are unfinished."""
    holder, found = holder_of(holder_state(cli, ddb)), records(folder)
    if holder is not None:
        if named is not None and named != holder:
            raise Refused(f"the item is frozen by the update attempt {holder}, not {named}")
        if holder not in found:
            raise Refused(f"the item is frozen by the update attempt {holder}, whose record is not on this machine")
        return holder
    if named is not None:
        if named not in found:
            raise Refused(f"no record of the update attempt {named} is on this machine")
        return named
    unfinished = sorted(name for name, lines in found.items() if not lines or lines[-1].get("kind") not in TERMINAL)
    if len(unfinished) > 1:
        raise Refused("several update attempts are unfinished: " + "; ".join(
            f"{name} (its last line {found[name][-1].get('kind') if found[name] else 'none'})" for name in unfinished)
            + "; name one: make owner ARGS=\"--update-recover ATTEMPT\"")
    return unfinished[0] if unfinished else None


def envelope(lines, candidate, cli, account):
    """Why the record cannot be the SELECTED attempt's in this command's scope; None when it can (v .25). Asked
    under the attempt's lock BEFORE anything is concluded from the record, appended to it or invoked: the begin line
    first; that line and every other naming the selected attempt; the account (the current credentials', read from
    STS), the function, the region and the table this command's. It needs neither the package nor the configuration."""
    if not lines or lines[0].get("kind") != "begin":
        return f"the record of {candidate} does not begin with its begin line"
    if any(line.get("attempt") != candidate for line in lines):
        return f"the record under the name {candidate} holds lines of another attempt"
    begin = lines[0]
    scope = (begin.get("account"), begin.get("function"), begin.get("region"), begin.get("table"))
    if scope != (account, cli.FUNCTION, cli.REGION, cli.TABLE):
        return f"the record is of another account, function, region or table ({scope}), not this command's"
    return None


def recorded(lines, cli, git):
    """The attempt's facts from its lines, whose envelope (above) was checked first: its identities meaningful, its
    package rebuilt from the recorded commit and checked against the recorded SHA-256. Refused when anything of it does
    not read whole (v .24)."""
    begin = lines[0]
    try:
        item, base = begin["item"], begin["baseline"]
        facts = {"attempt": begin["attempt"], "commit": begin["target"], "sha": begin["package"], "config": dict(begin["config"]),
                 "baseline": (base["revision"], base["sha"]), "read": (item["owner"], int(item["owner_version"]), item["journal"], int(item["origin_version"])),
                 "account": begin["account"]}
    except (KeyError, TypeError, ValueError):
        raise Refused("the record's begin line does not read whole") from None
    facts["frozen"] = next((line.get("frozen") for line in lines if line.get("kind") == "freeze"), None)
    installed = [line for line in lines if line.get("kind") == "installed"]
    facts["installed"] = (installed[-1].get("revision"), installed[-1].get("sha")) if installed else None
    facts["found_install"] = any(line.get("kind") == "install" for line in lines)
    if not isinstance(facts["frozen"], str):
        raise Refused("the record has no freeze line with its frozen text")
    if not meaningful(*facts["baseline"]) or (facts["installed"] is not None and not meaningful(*facts["installed"])):
        raise Refused("a recorded identity is no meaningful value")
    raw, sha, files = package(facts["commit"], cli.MODULES, git)
    if sha != facts["sha"]:
        raise Refused("the target's package, rebuilt from the recorded commit, is not the recorded one")
    facts.update(raw=raw, files=files)
    return facts


def recover(cli, clients=None, git=git, folder=None, now=time.time, monotonic=time.monotonic, sleep=time.sleep, fetch=None, invoke=None,
            attempt=None):
    """make owner ARGS="--update-recover [ATTEMPT]" (section 15, "Recovery", v .24): a candidate selected by the item's
    freeze holder (or named, or the one unfinished record), its lock taken, then its record AND the item read again
    under it. Every send has its own precondition, read fresh right before it, with the configuration and the target's
    package rebuilt from the recorded commit. 0, 1 or 2 as a run."""
    folder = folder or RECORDS
    if attempt is not None and not (isinstance(attempt, str) and len(attempt) == 32 and all(c in "0123456789abcdef" for c in attempt)):
        cli.say("UNRESOLVED (exit 2): an attempt is named by its 32 hexadecimal characters; nothing was sent")
        return 2
    try:
        clients = clients or updaters(cli.REGION)
        candidate = select(cli, clients["dynamodb"], folder, attempt)
    except Refused as refused:
        cli.say(f"UNRESOLVED (exit 2), nothing was sent: {refused}")
        return 2
    except OSError as failed:
        cli.say(f"UNRESOLVED (exit 2): the attempts' records could not be read ({type(failed).__name__}); nothing was sent")
        return 2
    if candidate is None:
        cli.say("no update attempt is unfinished on this machine; nothing was sent")
        return 1
    try:
        lock = hold(folder, candidate, now)
    except (Busy, OSError) as failed:
        cli.say(f"UNRESOLVED (exit 2), nothing was sent: {failed if isinstance(failed, Busy) else 'the attempt lock could not be taken (' + type(failed).__name__ + ')'}")
        return 2
    try:
        return recovered(cli, clients, git, folder, now, monotonic, sleep, fetch, invoke, candidate)
    finally:
        release_hold(lock)


def recovered(cli, clients, git, folder, now, monotonic, sleep, fetch, invoke, candidate):
    """recover()'s body, under the candidate's lock: the record and the item read AGAIN first."""
    try:
        lines = Record.read(folder / f"{candidate}.jsonl")
        holder = holder_of(holder_state(cli, clients["dynamodb"]))
    except Refused as refused:
        cli.say(f"UNRESOLVED (exit 2), nothing was sent: {refused}")
        return 2
    except OSError as failed:
        cli.say(f"UNRESOLVED (exit 2): the record could not be read ({type(failed).__name__}); nothing was sent")
        return 2
    if holder is not None and holder != candidate:
        cli.say(f"UNRESOLVED (exit 2): the item is now frozen by the update attempt {holder}, not {candidate}; nothing was sent")
        return 2
    try:
        account = cli.account_of(clients)                  # the current credentials' account, for the envelope (v .25)
    except cli.Refused as refused:
        cli.say(f"UNRESOLVED (exit 2), nothing was sent: {refused}")
        return 2
    wrong = envelope(lines, candidate, cli, account)       # before any early return, appended line or invoke
    if wrong:
        cli.say(f"UNRESOLVED (exit 2): {wrong}; nothing was sent")
        return 2
    last = lines[-1].get("kind")
    cli.say(f"attempt {candidate}: its last line is {last!r}")
    if last == "begin":
        cli.say("ABANDONED (exit 1): that attempt sent nothing")
        return 1
    if last == "freeze-refused":
        cli.say("NEVER FROZEN (exit 1): its first freeze was refused by its condition; nothing is sent")
        return 1
    if last == "unfrozen-old":
        cli.say("NOT INSTALLED (exit 1): the owner was released on the code it ran before")
        return 1
    if last == "done":
        cli.say("COMPLETE (exit 0): nothing is sent")
        return 0
    record = Record(cli.record_attempt, candidate, folder)
    if last == "released":                                # test (b) was positive: terminal; the check is an observation
        return observe(cli, record, now, invoke or (lambda: check_invoke(cli)), f"attempt {candidate}, released")
    if last == "check":                                   # its outcome is not known: no second invoke
        try:
            record.line("done", now, check="check not observed")
        except OSError as failed:
            cli.say(f"COMPLETE (exit 0): the release is established; the done line could not be written ({type(failed).__name__})")
            return 0
        cli.say("COMPLETE (exit 0): the release is established; the check's invoke was begun and its outcome is not known; it is not made again")
        return 0
    try:
        try:
            wrong, before = configuration_problems(clients["lambda"], cli.FUNCTION, cli.empty_vpc)
        except Exception as failed:  # noqa: BLE001
            raise Refused(f"the function's configuration could not be read ({error_of(failed)[0]})") from None
        _, problems = section_two(cli, clients, before.get("Configuration") or {}, run=False)
        if wrong + problems:
            raise Refused("; ".join(wrong + problems))
        facts = recorded(lines, cli, git)
    except Refused as refused:
        cli.say(f"UNRESOLVED (exit 2), nothing was sent: {refused}")
        return 2
    machine = Attempt(cli, clients, record, facts, now, monotonic, sleep, fetch or cli.download, invoke or (lambda: check_invoke(cli)))
    if last == "freeze":
        if machine.freeze(resume=True) != "frozen":
            return machine.stop("the freeze is not confirmed: the item reads neither frozen by this attempt nor as at `begin`")
        try:
            machine.line("frozen")
        except Unrecorded as unrecorded:
            return machine.stop(str(unrecorded))
        last = "frozen"
    return machine.onwards(last)
