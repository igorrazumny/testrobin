"""REQ-594 step 6: make owner ARGS="--update [--target COMMIT] | --update-recover", new code for the LIVE owner's function.
Its contract is the step 6 adapter design, section 15 (v .22), with the owner's contract,
section 4c (v .15), and the wake commands' contract, section 9 (v .6).

This first part holds what every send rests on, and sends nothing itself:
- the attempt's record (one file per attempt, each line fsynced before the action it names);
- the target and its package (a FIRST-PARENT commit of origin/main, or this checkout equal to origin/main; its five
  modules zipped deterministically);
- the configuration the operating model needs (A1 and A2);
- the protocol-rest predicate, written out in section 15.
The freeze, the install, the barrier, the release, the check and the recovery are built on these."""
import base64
import hashlib
import io
import json
import subprocess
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
    """The commit to install. With --target, it must be on origin/main's FIRST-PARENT line (a released main state: a
    commit reachable only through a merged branch, a rejected head among them, is refused). Without it, this checkout,
    which must be origin/main exactly and clean."""
    main = git("rev-parse", "origin/main").decode().strip()
    if given is None:
        if git("rev-parse", "HEAD").decode().strip() != main:
            raise Refused("this checkout is not origin/main: run it from a clean main, or name --target")
        if git("status", "--porcelain").decode().strip():
            raise Refused("this checkout has changes: the target is a clean main")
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


def rest_problems(state, want, form_problems, whole, text):
    """Why the owner's state and what is wanted are not at PROTOCOL rest (section 15, written out); empty when they are.
    `form_problems` is owner_cli's check of every rendered member's form; the journal's whole-journal check is the
    caller's, with the mover's own unsound(). Physical rest is not claimed."""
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
    if state.get("route", "alb") != "alb":
        wrong.append("its route is not alb: part 5's route model is not in this code")
    if not isinstance(state.get("done", []), list):
        wrong.append("its done is not a list")
    if wrong:
        return wrong
    pending = wake["pending"]
    if want.get("wake", 0) > pending:
        wrong.append("a wake is asked and not yet latched")
    if want.get("sleep", 0) > state.get("sleep_seen", 0):
        wrong.append("a sleep is asked and not yet seen")
    if want.get("back", 0) > state.get("back_seen", 0):
        wrong.append("a way back is asked and not yet seen")
    if want.get("direct", 0) or want.get("leave", 0) or want.get("commit") is not None:
        wrong.append("a route intent is wanted, which this code has no branch for: it is not \"nothing wanted\"")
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
