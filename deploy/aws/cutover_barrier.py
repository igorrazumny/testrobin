"""REQ-481 clause 6, build plan revision 6, point 1 (the plan): the barrier of the
cutover step (make end-legacy-runs), proved with the operator's credentials before any row is looked at.

Three things, each from the thing itself, in this order:
1. The release, not a revision number. The step is given the image's digest. The registry must hold that image with
   exactly one tag of the form commit-<40 hex> (the deploy gives a built image that tag; an image built from a
   changed tree carries commit-<id>-dirty and is refused), and that commit must have clause 6a's merge among its
   ancestors in this clone. A digest the registry does not know, a commit this clone does not have, or a commit
   from before clause 6a is refused.
2. It is serving. The service is active with exactly one deployment, its rollout completed, nothing pending, and at
   least one task of the service RUNNING that reports that digest for every container (read from the task, not from
   its definition). No running task is not a pass.
3. Every old writer is known and ended. Every task of the cluster, in both desired states, is described, and so is
   every task this step or the deploy ever wrote down, whether a listing still shows it or not: what was seen once
   is never forgotten. There are two records, each one create-only parameter per
   task. A task that is not stopped and reports another image is an old task: /testrobin/cutover/old-tasks/, which
   the deploy also writes. Every other task a listing shows is written into /testrobin/cutover/seen-tasks/ as soon
   as that listing has been read, before it is described or anything else is read: one whose image cannot be read
   yet, or that ECS cannot describe, could be an old task, and a later read that fails must not make the step
   forget it. A task that is old, or cannot be judged, refuses the barrier now. On a
   later run every old task needs STOPPED
   from ECS, and every seen task needs to be stopped or to report the release's image for every container; a task
   of either record that ECS no longer knows needs the sweep's rule (backend/run_owner.py: missing on
   MISSING_CHECKS askings over at least MISSING_SPAN_S seconds). One absence is never an end.
   The tasks of the service that run the release must be as many as the service says are running: one of them is
   no proof about the others. And the deploy must have taken its snapshot: an old task written down, or its
   note that it found none to write down (/testrobin/cutover/snapshots/); neither is no pass.
A failed write must not lose what a failed read no longer can: before a run looks at the cluster
it raises a fence and lowers it only when everything it saw is written down. A run that could not write a task
down, could not lower its fence, or was cut off, leaves its fence raised; every later run then refuses, whatever
the listings show, until it is resolved (make end-legacy-runs ARGS=--resolve; OPERATIONS says what that requires).
Whatever of a listing's answer names a task is noted before that answer is refused for anything else.
A fence belongs to one attempt (the class named on 210d840: ownership and freshness across attempts). Each run
creates a parameter of its own name under /testrobin/cutover/attempts/ and only ever deletes that name, so a
delete that is repeated, by this program or inside the AWS CLI, can never remove another attempt's fence. A run
goes on only when no fence but its own is raised, and it reads the records only then, under its fence: what an
attempt that ended before it wrote down is in the history it judges by.
With write=False (the step's --check) nothing is written down and no fence is raised: such a run says what it
would have recorded, refuses while a fence is raised, and proves nothing for a later one.
Anything denied, partial, conflicting or unreadable raises Refused with what could not be proved; nothing here
touches a row. Standard library only; it calls the aws and git commands, for which the tests put stand-ins.
"""
import json
import os
import re
import subprocess
import time

REGION = "us-east-2"
PROJECT = "testrobin"
RECORD = f"/{PROJECT}/cutover/old-tasks"
SEEN = f"/{PROJECT}/cutover/seen-tasks"       # tasks that could not be judged when they were seen
FENCES = f"/{PROJECT}/cutover/attempts"   # one parameter per attempt: raised before it looks, lowered when all it saw is written
SNAPSHOTS = f"/{PROJECT}/cutover/snapshots"   # the deploy's notes that it looked, also when it found no task
NOTE = "the deploy looked at the cluster's tasks before it changed the service"   # deploy-fargate.sh's own words
NOTE_NAME = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9]+")                                 # its time and its process
CLAUSE_6A = "ed7c58ecba726d0f5045c8db812c7861a12c4189"   # the merge of #505: main holds clause 6a from here on
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
COMMIT_TAG = re.compile(r"commit-([0-9a-f]{40})")
MISSING_CHECKS = 3        # backend/run_owner.py's rule for a task ECS no longer knows; a test holds them equal
MISSING_SPAN_S = 180
ERROR = re.compile(r"(?:aws: \[ERROR\]: )?An error occurred \(([A-Za-z0-9.]+)\) when calling the (\w+) operation")


class Refused(Exception):
    """The barrier is not proved; the text says what could not be."""


class NotNoted(Refused):
    """A run saw a task and could not write it down, or could not lower its fence: the fence stays raised, and no
    later run proves anything until an operator has resolved it."""


def aws(*args):
    """(exit status, out, err) of one aws call; a call that cannot run is a failure, never an answer."""
    try:
        r = subprocess.run(["aws", *args, "--region", REGION], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", type(exc).__name__
    return r.returncode, r.stdout, r.stderr


def git(root, *args):
    try:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=60).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 255


def first_line(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return (lines or ["no answer"])[0][:300]


def code_of(err, operation):
    """The service's own code of a failed call, read from the start of the first line with text and only for the
    operation that was asked: a denial can name a caller called by any word."""
    found = ERROR.match(first_line(err))
    return found.group(1) if found and found.group(2) == operation else None


def asked(what, *args):
    """One read, as JSON. A failed call or an answer that is no JSON object is a refusal."""
    rc, out, err = aws(*args, "--output", "json")
    if rc != 0:
        raise Refused(f"{what} could not be read ({first_line(err)})")
    try:
        answer = json.loads(out)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise Refused(f"{what}: the answer is not a JSON object")
    return answer


def task_form(account):
    return re.compile(rf"arn:aws:ecs:{REGION}:{account}:task/{PROJECT}/([0-9a-f]{{32}})")


# --- 1. the release ---------------------------------------------------------------------------------------------------------
def release(digest, root):
    """The commit the image was built from, or Refused."""
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise Refused("the image's digest was not given as sha256:<64 hex>")
    rc, out, err = aws("ecr", "describe-images", "--repository-name", PROJECT, "--image-ids", f"imageDigest={digest}",
                       "--output", "json")
    if rc != 0:
        if code_of(err, "DescribeImages") == "ImageNotFoundException":
            raise Refused("the registry holds no image of that digest")
        raise Refused(f"the registry could not be read ({first_line(err)})")
    try:
        details = json.loads(out).get("imageDetails")
    except (ValueError, AttributeError):
        details = None
    if (not isinstance(details, list) or len(details) != 1 or not isinstance(details[0], dict)
            or details[0].get("imageDigest") != digest):
        raise Refused("the registry's answer is not that one image")
    tags = details[0].get("imageTags") or []
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise Refused("the registry's answer does not list the image's tags")
    named = [tag for tag in tags if tag.startswith("commit-")]
    commits = [COMMIT_TAG.fullmatch(tag).group(1) for tag in named if COMMIT_TAG.fullmatch(tag)]
    if len(named) != 1 or len(commits) != 1:
        raise Refused(f"the image does not carry exactly one tag commit-<the commit it was built from> (it carries "
                      f"{len(named)}: a tree with changes gives -dirty, an older deploy none); build and deploy from a clean main")
    commit = commits[0]
    if git(root, "cat-file", "-e", commit + "^{commit}") != 0:
        raise Refused("this clone does not have the commit the image was built from; fetch main and run this again")
    held = git(root, "merge-base", "--is-ancestor", CLAUSE_6A, commit)
    if held == 1:
        raise Refused("the image was built from a commit that does not hold clause 6a (no run without its owner)")
    if held != 0:
        raise Refused("whether the image's commit holds clause 6a could not be told from this clone")
    return commit


# --- 2. it is serving, and 3. the tasks of the cluster -------------------------------------------------------------------------
def service():
    """The one service, as ECS describes it, when it is active with one completed deployment and nothing pending."""
    answer = asked("the service", "ecs", "describe-services", "--cluster", PROJECT, "--services", PROJECT)
    services, failures = answer.get("services"), answer.get("failures")
    if not isinstance(services, list) or not isinstance(failures, list) or len(services) != 1 or failures:
        raise Refused("ECS did not answer with exactly the one service")
    one = services[0] if isinstance(services[0], dict) else {}
    deployments = one.get("deployments")
    if one.get("status") != "ACTIVE" or not isinstance(deployments, list):
        raise Refused(f"the service is not active ({one.get('status')})")
    if len(deployments) != 1 or not isinstance(deployments[0], dict):
        raise Refused(f"the service has {len(deployments)} deployments; the cutover's deployment must be the only one")
    if deployments[0].get("status") != "PRIMARY" or deployments[0].get("rolloutState") != "COMPLETED":
        raise Refused(f"the service's deployment has not completed ({deployments[0].get('rolloutState')})")
    counts = [one.get(key) for key in ("desiredCount", "runningCount", "pendingCount")]
    if not all(isinstance(n, int) and not isinstance(n, bool) for n in counts):
        raise Refused("the service's task counts are unreadable")
    if counts[1] < 1 or counts[1] != counts[0] or counts[2] != 0:
        raise Refused(f"the service is not running as desired (desired {counts[0]}, running {counts[1]}, pending {counts[2]})")
    return one


def described(arns):
    """({arn: task}, {arn: reason}) for these tasks, asked 100 at a time. An ARN ECS says nothing about is a refusal."""
    tasks, failures = {}, {}
    for at in range(0, len(arns), 100):
        part = arns[at:at + 100]
        answer = asked("the tasks", "ecs", "describe-tasks", "--cluster", PROJECT, "--tasks", *part)
        for task in answer.get("tasks") or []:
            if isinstance(task, dict) and task.get("taskArn") in part and isinstance(task.get("lastStatus"), str):
                tasks[task["taskArn"]] = task
        for failure in answer.get("failures") or []:
            if isinstance(failure, dict) and failure.get("arn") in part:
                failures[failure["arn"]] = str(failure.get("reason"))
        silent = [arn for arn in part if arn not in tasks and arn not in failures]
        if silent or set(tasks) & set(failures):
            raise Refused(f"ECS gave no clear answer about {len(silent) or 'some'} task(s) it was asked about")
    return tasks, failures


def cluster_tasks(account, note=None):
    """Every task of the cluster ECS lists, in both desired states, described. `note(arn)` is called for each task
    as soon as its listing has been read and checked, before any further read that could fail: what a listing
    showed once must not depend on the reads after it."""
    form, arns = task_form(account), []
    for desired in ("RUNNING", "STOPPED"):   # a task told to stop is gone from the default listing while it may still run
        answer = asked(f"the cluster's tasks (desired {desired})", "ecs", "list-tasks", "--cluster", PROJECT,
                       "--desired-status", desired)
        listed = answer.get("taskArns")
        if not isinstance(listed, list):
            raise Refused(f"the listing of the cluster's tasks (desired {desired}) is not whole")
        for arn in listed:   # whatever of an answer names a task is noted first, also when the answer is then refused
            if isinstance(arn, str) and form.fullmatch(arn) and arn not in arns:
                arns.append(arn)
                if note is not None:
                    note(arn)
        if answer.get("nextToken"):
            raise Refused(f"the listing of the cluster's tasks (desired {desired}) is not whole")
        if not all(isinstance(arn, str) and form.fullmatch(arn) for arn in listed):
            raise Refused("the listing named something that is not a task of this cluster")
    return described(arns)


def judge(tasks, failures, digest):
    """(how many tasks of the service run the image, [(arn, status)] not stopped on another image,
    [(arn, why)] that cannot be judged)."""
    serving, old, unknown = 0, [], []
    for arn, task in sorted(tasks.items()):
        last = task["lastStatus"]
        if last == "STOPPED":
            continue
        ours = on_release(task, digest)
        if ours is None:
            unknown.append((arn, f"its image cannot be read yet (last status {last})"))
        elif ours:
            serving += 1 if task.get("group") == f"service:{PROJECT}" and last == "RUNNING" else 0
        else:
            old.append((arn, last))
    unknown += [(arn, f"ECS lists it and cannot describe it ({reason})") for arn, reason in sorted(failures.items())]
    return serving, old, unknown


# --- the record of old tasks ---------------------------------------------------------------------------------------------------
def record(account, path=RECORD):
    """The ARNs written down under one path, each checked: a String whose value is a task of this cluster and whose
    name is that task's id."""
    answer = asked(f"the record {path}", "ssm", "get-parameters-by-path", "--path", path)
    entries = answer.get("Parameters")
    if not isinstance(entries, list) or answer.get("NextToken"):
        raise Refused(f"the record {path} is not whole")
    form, arns = task_form(account), []
    for entry in entries:
        value = entry.get("Value") if isinstance(entry, dict) else None
        found = form.fullmatch(value) if isinstance(value, str) else None
        if not found or entry.get("Type") != "String" or entry.get("Name") != f"{path}/{found.group(1)}":
            raise Refused(f"the record {path} holds an entry that is not a task of this cluster under its own id")
        arns.append(value)
    return sorted(set(arns))


def snapshots():
    """How many notes the deploy left that it took its snapshot of the cluster's tasks. A note is what the deploy
    writes and nothing else: a String named by its time and process under that path, holding the deploy's sentence.
    Anything else under the path is not a note, and the notes are then not trusted at all."""
    answer = asked("the deploy's snapshot notes", "ssm", "get-parameters-by-path", "--path", SNAPSHOTS)
    entries = answer.get("Parameters")
    if not isinstance(entries, list) or answer.get("NextToken"):
        raise Refused("the deploy's snapshot notes are not whole")
    for e in entries:
        name = e.get("Name") if isinstance(e, dict) else None
        if not (isinstance(name, str) and name.startswith(SNAPSHOTS + "/") and NOTE_NAME.fullmatch(name[len(SNAPSHOTS) + 1:])
                and e.get("Type") == "String" and e.get("Value") == NOTE):
            raise Refused("the deploy's snapshot notes hold an entry that is not such a note")
    return len(entries)


def fences():
    """{name: since when} of every attempt's fence that is raised."""
    answer = asked("the attempts' fences", "ssm", "get-parameters-by-path", "--path", FENCES)
    entries = answer.get("Parameters")
    if not isinstance(entries, list) or answer.get("NextToken"):
        raise Refused("the attempts' fences are not whole")
    found = {}
    for entry in entries:
        name = entry.get("Name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.startswith(FENCES + "/") or not isinstance(entry.get("Value"), str):
            raise Refused("the attempts' fences hold an entry that cannot be read")
        found[name] = entry["Value"]
    return found


def raise_fence(clock=time.time):
    """Before a run looks at the cluster: its own fence, under a name no other attempt has or will have. Returns
    the name. When the create's answer is lost the fence may stand: it then stops later runs until it is resolved."""
    now = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(clock()))
    name = f"{FENCES}/{now}-{os.getpid()}-{os.urandom(6).hex()}"
    rc, _, err = aws("ssm", "put-parameter", "--name", name, "--type", "String", "--no-overwrite", "--value", now, "--description",
                     "REQ-481: a run of make end-legacy-runs is looking at the cluster's tasks; it removes this when all it saw is written down")
    if rc != 0:
        raise Refused(f"the run's fence could not be raised ({first_line(err)}); the cluster was not looked at. If its "
                      "create was stored all the same, the next run says so")
    return name


def lower_fence(name):
    """This attempt's own fence, by its own name, and only when everything the attempt saw is written down. The
    name is never used again, so a repeated delete cannot meet another attempt's fence."""
    err = ""
    for _ in range(3):
        rc, _, err = aws("ssm", "delete-parameter", "--name", name)
        if rc == 0 or code_of(err, "DeleteParameter") == "ParameterNotFound":
            return
    raise NotNoted(f"everything this run saw is written down, and its fence {name} could not be lowered ({first_line(err)}): "
                   "make end-legacy-runs ARGS=--resolve lowers it")


def write_down(arn, path=RECORD):
    """One create, never a replacement; an entry already there is the same entry."""
    rc, _, err = aws("ssm", "put-parameter", "--name", f"{path}/{arn.rsplit('/', 1)[1]}", "--type", "String",
                     "--value", arn, "--no-overwrite", "--description",
                     "REQ-481: a task seen at the cutover; make end-legacy-runs proves it stopped or on the release")
    if rc != 0 and code_of(err, "PutParameter") != "ParameterAlreadyExists":
        raise Refused(f"a task could not be written down ({first_line(err)})")


def on_release(task, digest):
    """True when every container of a described task reports the release's image; None when that cannot be read."""
    containers = task.get("containers")
    digests = [c.get("imageDigest") if isinstance(c, dict) else None for c in containers] if isinstance(containers, list) else []
    if not digests or not all(isinstance(d, str) and DIGEST.fullmatch(d) for d in digests):
        return None
    return all(d == digest for d in digests)


def ended(arns, sleep=time.sleep, clock=time.monotonic, seen=(), digest=None):
    """(how many ECS says are STOPPED, how many it no longer knows by the rule, how many run the release) for the
    written tasks, or Refused. Only a task of `seen` may count by running the release; an old task must have ended."""
    pending, missing, stopped, gone, ours = list(arns), {}, 0, 0, 0
    for check in range(MISSING_CHECKS):
        if check:
            sleep(MISSING_SPAN_S / (MISSING_CHECKS - 1))
        tasks, failures = described(pending)
        now = clock()
        for arn in list(pending):
            name = arn.rsplit("/", 1)[1]
            if arn in tasks:
                last = tasks[arn]["lastStatus"]
                if last == "STOPPED":
                    stopped += 1
                elif arn in seen and on_release(tasks[arn], digest):
                    ours += 1
                elif arn in seen:
                    raise Refused(f"a task seen earlier is neither stopped nor shown to run the release (task {name}, last status {last})")
                else:
                    raise Refused(f"an old task has not stopped (task {name}, last status {last})")
                pending.remove(arn)
            elif failures[arn] != "MISSING":
                raise Refused(f"ECS could not say whether a written task has stopped (task {name}: {failures[arn]})")
            else:
                times = missing.setdefault(arn, [])
                times.append(now)
                if len(times) >= MISSING_CHECKS and times[-1] - times[0] >= MISSING_SPAN_S:
                    gone += 1
                    pending.remove(arn)
        if not pending:
            return stopped, gone, ours
    raise Refused(f"{len(pending)} written task(s) ECS no longer knows were not confirmed gone over {MISSING_SPAN_S} s")


# --- the whole barrier -----------------------------------------------------------------------------------------------------------
def prove(account, digest, root, say=print, sleep=time.sleep, clock=time.monotonic, write=True):
    """The barrier, in its order. Returns what was proved; raises Refused with what could not be."""
    commit = release(digest, root)
    say(f"the release: the image was built from commit {commit[:12]}, which holds clause 6a")
    running = service()["runningCount"]
    noted = "written down" if write else "NOT written down (this run only reads)"
    known, seen, lost, problem = [], [], [], None

    def note(arn):   # every task a listing shows is in a record before anything else is read
        if arn not in known and arn not in seen:
            if write:
                try:
                    write_down(arn, SEEN)
                except Refused as refused:
                    lost.append(arn)
                    say(f"NOT written down: task ARN {arn} was listed and its record could not be written ({refused})")
                    return
                seen.append(arn)
            say(f"{noted}: task {arn.rsplit('/', 1)[1]} was listed and is in no record yet")
    own = raise_fence() if write else None
    try:   # an interruption that is not a refusal (a kill, a key) leaves the fence raised: what was seen then is not known
        others = sorted(name for name in fences() if name != own)
        if others:
            raise Refused(f"another attempt's fence is raised ({', '.join(name.rsplit('/', 1)[1] for name in others)}): a run is at "
                          "work, or one ended without writing down all it saw, so nothing is proved until that is resolved "
                          "(OPERATIONS: make end-legacy-runs ARGS=--resolve says what it requires)")
        # the records are read under the fence, after every earlier attempt has ended: never a view from before it
        known[:], seen[:] = record(account, RECORD), record(account, SEEN)
        tasks, failures = cluster_tasks(account, note)
    except Refused as refused:
        problem = refused
    if lost:
        raise NotNoted(f"{len(lost)} task(s) were seen and could not be written down, so this run's fence {own} stays raised "
                       f"and nothing is proved until they are: make end-legacy-runs ARGS='--resolve {' '.join(lost)}'")
    if own:
        lower_fence(own)
    if problem is not None:
        raise problem
    # what was written down is asked about by name, whether a listing still shows it or not
    more, _ = described([arn for arn in known + seen if arn not in tasks and arn not in failures])
    tasks.update(more)
    serving, old, unknown = judge(tasks, failures, digest)
    for arn, _ in old:
        if arn not in known:
            if write:
                write_down(arn, RECORD)
            say(f"{noted}: task {arn.rsplit('/', 1)[1]} runs another image and was not in the record")
    if old:
        raise Refused("; ".join(f"task {arn.rsplit('/', 1)[1]} runs another image and is {status}" for arn, status in old)
                      + ": every task from before the cutover must have stopped")
    if unknown:
        raise Refused("; ".join(f"task {arn.rsplit('/', 1)[1]}: {why}" for arn, why in unknown) + ": run this again")
    if serving < 1:
        raise Refused("no task of the service is running the image")
    if serving != running:
        raise Refused(f"the service says {running} task(s) are running, and {serving} of its tasks were found running "
                      "the image: the others are not accounted for; run this again")
    say(f"it is serving: one completed deployment, all {serving} running task(s) of the service on the image, read from the tasks")
    if not known and not snapshots():
        raise Refused("the deploy that replaced the old release left no snapshot: no task written down under "
                      f"{RECORD}/ and no note under {SNAPSHOTS}/ that it found none; without it nothing proves that every "
                      "old task has stopped")
    stopped, gone, ours = ended(known + [arn for arn in seen if arn not in known], sleep, clock, seen=set(seen) - set(known), digest=digest)
    say(f"every written task is accounted for: {stopped} stopped as ECS says, {gone} no longer known to ECS on "
        f"{MISSING_CHECKS} askings over {MISSING_SPAN_S} s, {ours} seen earlier and now running the release")
    return {"commit": commit, "serving": serving, "stopped": stopped, "gone": gone, "on_release": ours}
