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
3. Every old writer is known and ended. Every task of the cluster, in both desired states, is described. One that
   is not stopped and reports another image is an old task: it is added to the record (one create-only parameter
   per task under /testrobin/cutover/old-tasks/, which the deploy also writes) and the barrier is not proved. One
   whose image cannot be read yet, or that ECS lists and cannot describe, is unknown: the barrier is not proved, and
   nothing is added for it. Then every entry of the record needs STOPPED from ECS, or the sweep's rule for a task
   ECS no longer knows (backend/run_owner.py: missing on MISSING_CHECKS askings over at least MISSING_SPAN_S
   seconds). One absence is never an end. An empty record is not a pass either: the deploy that made the cutover
   writes down what it replaced.
Anything denied, partial, conflicting or unreadable raises Refused with what could not be proved; nothing here
touches a row. Standard library only; it calls the aws and git commands, for which the tests put stand-ins.
"""
import json
import re
import subprocess
import time

REGION = "us-east-2"
PROJECT = "testrobin"
RECORD = f"/{PROJECT}/cutover/old-tasks"
CLAUSE_6A = "ed7c58ecba726d0f5045c8db812c7861a12c4189"   # the merge of #505: main holds clause 6a from here on
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
COMMIT_TAG = re.compile(r"commit-([0-9a-f]{40})")
MISSING_CHECKS = 3        # backend/run_owner.py's rule for a task ECS no longer knows; a test holds them equal
MISSING_SPAN_S = 180
ERROR = re.compile(r"(?:aws: \[ERROR\]: )?An error occurred \(([A-Za-z0-9.]+)\) when calling the (\w+) operation")


class Refused(Exception):
    """The barrier is not proved; the text says what could not be."""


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


def cluster_tasks(account):
    """Every task of the cluster ECS lists, in both desired states, described."""
    form, arns = task_form(account), []
    for desired in ("RUNNING", "STOPPED"):   # a task told to stop is gone from the default listing while it may still run
        answer = asked(f"the cluster's tasks (desired {desired})", "ecs", "list-tasks", "--cluster", PROJECT,
                       "--desired-status", desired)
        listed = answer.get("taskArns")
        if not isinstance(listed, list) or answer.get("nextToken"):
            raise Refused(f"the listing of the cluster's tasks (desired {desired}) is not whole")
        for arn in listed:
            if not isinstance(arn, str) or not form.fullmatch(arn):
                raise Refused("the listing named something that is not a task of this cluster")
            if arn not in arns:
                arns.append(arn)
    return described(arns)


def judge(tasks, failures, digest):
    """(how many tasks of the service run the image, [(arn, status)] not stopped on another image,
    [(arn, why)] that cannot be judged)."""
    serving, old, unknown = 0, [], []
    for arn, task in sorted(tasks.items()):
        last = task["lastStatus"]
        if last == "STOPPED":
            continue
        containers = task.get("containers")
        digests = [c.get("imageDigest") if isinstance(c, dict) else None for c in containers] if isinstance(containers, list) else []
        if not digests or not all(isinstance(d, str) and DIGEST.fullmatch(d) for d in digests):
            unknown.append((arn, f"its image cannot be read yet (last status {last})"))
        elif all(d == digest for d in digests):
            serving += 1 if task.get("group") == f"service:{PROJECT}" and last == "RUNNING" else 0
        else:
            old.append((arn, last))
    unknown += [(arn, f"ECS lists it and cannot describe it ({reason})") for arn, reason in sorted(failures.items())]
    return serving, old, unknown


# --- the record of old tasks ---------------------------------------------------------------------------------------------------
def record(account):
    """The ARNs written down, each checked: a String whose value is a task of this cluster and whose name is that
    task's id."""
    answer = asked("the record of old tasks", "ssm", "get-parameters-by-path", "--path", RECORD)
    entries = answer.get("Parameters")
    if not isinstance(entries, list) or answer.get("NextToken"):
        raise Refused("the record of old tasks is not whole")
    form, arns = task_form(account), []
    for entry in entries:
        value = entry.get("Value") if isinstance(entry, dict) else None
        found = form.fullmatch(value) if isinstance(value, str) else None
        if not found or entry.get("Type") != "String" or entry.get("Name") != f"{RECORD}/{found.group(1)}":
            raise Refused("the record of old tasks holds an entry that is not a task of this cluster under its own id")
        arns.append(value)
    return sorted(set(arns))


def write_down(arn):
    """One create, never a replacement; an entry already there is the same entry."""
    rc, _, err = aws("ssm", "put-parameter", "--name", f"{RECORD}/{arn.rsplit('/', 1)[1]}", "--type", "String",
                     "--value", arn, "--no-overwrite", "--description",
                     "REQ-481: a task from before the cutover; make end-legacy-runs proves it stopped")
    if rc != 0 and code_of(err, "PutParameter") != "ParameterAlreadyExists":
        raise Refused(f"an old task could not be written down ({first_line(err)})")


def ended(arns, sleep=time.sleep, clock=time.monotonic):
    """(how many ECS says are STOPPED, how many it no longer knows by the rule) for the written tasks, or Refused."""
    pending, missing, stopped, gone = list(arns), {}, 0, 0
    for check in range(MISSING_CHECKS):
        if check:
            sleep(MISSING_SPAN_S / (MISSING_CHECKS - 1))
        tasks, failures = described(pending)
        now = clock()
        for arn in list(pending):
            name = arn.rsplit("/", 1)[1]
            if arn in tasks:
                if tasks[arn]["lastStatus"] != "STOPPED":
                    raise Refused(f"an old task has not stopped (task {name}, last status {tasks[arn]['lastStatus']})")
                stopped += 1
                pending.remove(arn)
            elif failures[arn] != "MISSING":
                raise Refused(f"ECS could not say whether an old task has stopped (task {name}: {failures[arn]})")
            else:
                seen = missing.setdefault(arn, [])
                seen.append(now)
                if len(seen) >= MISSING_CHECKS and seen[-1] - seen[0] >= MISSING_SPAN_S:
                    gone += 1
                    pending.remove(arn)
        if not pending:
            return stopped, gone
    raise Refused(f"{len(pending)} old task(s) ECS no longer knows were not confirmed gone over {MISSING_SPAN_S} s")


# --- the whole barrier -----------------------------------------------------------------------------------------------------------
def prove(account, digest, root, say=print, sleep=time.sleep, clock=time.monotonic):
    """The barrier, in its order. Returns what was proved; raises Refused with what could not be."""
    commit = release(digest, root)
    say(f"the release: the image was built from commit {commit[:12]}, which holds clause 6a")
    service()
    tasks, failures = cluster_tasks(account)
    serving, old, unknown = judge(tasks, failures, digest)
    known = record(account)
    for arn, _ in old:
        if arn not in known:
            write_down(arn)
            say(f"written down: task {arn.rsplit('/', 1)[1]} runs another image and was not in the record")
    if old:
        raise Refused("; ".join(f"task {arn.rsplit('/', 1)[1]} runs another image and is {status}" for arn, status in old)
                      + ": every task from before the cutover must have stopped")
    if unknown:
        raise Refused("; ".join(f"task {arn.rsplit('/', 1)[1]}: {why}" for arn, why in unknown) + ": run this again")
    if serving < 1:
        raise Refused("no task of the service is running the image")
    say(f"it is serving: one completed deployment, {serving} task(s) of the service running the image, read from the tasks")
    if not known:
        raise Refused("no task from before the cutover was written down: the deploy that replaced the old release "
                      f"writes them under {RECORD}/, and without them nothing proves that every old task has stopped")
    stopped, gone = ended(known, sleep, clock)
    say(f"every old task has ended: {stopped} stopped as ECS says, {gone} no longer known to ECS on {MISSING_CHECKS} "
        f"askings over {MISSING_SPAN_S} s")
    return {"commit": commit, "serving": serving, "stopped": stopped, "gone": gone}
