"""REQ-481 clause 6, build plan revision 6 (the plan): make end-legacy-runs, the
operator's step after the cutover deploy. Rows of runs from before run ownership read "running" and name no owner;
nobody can judge their owner, so this step ends them once. It is part of the cutover's acceptance: until it has
ended with DONE the cutover is not finished, and it is safe to run again.

  end_legacy_runs.py sha256:<digest>          the step, for the image the cutover deployed (the deploy prints it)
  end_legacy_runs.py --check sha256:<digest>  the barrier and one read-only task: nothing is stored, written down or
                                              changed (so a later run does not know what this one saw)
  end_legacy_runs.py --prove-role             a rehearsal of the capture role's rights with real calls, on a proof
                                              parameter under the same policy; removes what it made
  end_legacy_runs.py --status                 only reads: the marker, the record, whether a scope and the role exist
  end_legacy_runs.py --cleanup                removes what interrupted runs left in ECS and the logs
  end_legacy_runs.py --resolve [<task ARN> ...]  after a run that left its fence raised (it saw a task it could not
                                              write down, or was cut off): writes the named tasks down, then lowers
                                              the fences; OPERATIONS says what must be established first

The step, in its order (each from the thing itself; whatever cannot be read stops it with no row touched):
1. The marker /testrobin/cutover/finished: when it exists there is nothing to do.
2. The barrier (cutover_barrier.py): the release by its image digest and commit, serving, every old task ended.
3. The scope, fixed once. When /testrobin/cutover/legacy-runs does not exist, the capture role is made (it may
   create that one parameter, never overwrite it, never read it; set, read back, proved with IAM's simulator) and one
   task of the cutover's own image stores the rows' ids itself. The ids never pass through a log, a console, a task
   definition or this script's output. A stored scope is used as it is, never replaced; one of another image stops
   the step.
4. The write: a second task gets the stored scope injected by the execution role, checks that it is on the database
   the scope names, ends the listed rows conditionally and reads them back (end_legacy_runs_task.py).
5. The marker is created, the capture role removed, and what the tasks made in ECS and the logs is removed.
Standard library only; it calls the aws and git commands. Its tasks' program is end_legacy_runs_task.py.
"""
import datetime
import importlib.util
import json
import os
import random
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


barrier = load("cutover_barrier")
program = load("end_legacy_runs_task")
Refused = barrier.Refused
REGION, PROJECT = barrier.REGION, barrier.PROJECT
SCOPE = f"/{PROJECT}/cutover/legacy-runs"
MARKER = f"/{PROJECT}/cutover/finished"
ROLE = f"{PROJECT}-cutover-capture"
PROOF_ROLES = f"{PROJECT}-cutover-proof-"     # each rehearsal has a role of its own: this prefix, its time and a number
PREFIX = f"{PROJECT}-legacy"                 # every run's task definition family and log begin with this
# The AWS CLI's own image, for the rehearsal only: the index's digest as read on 2026-11-20 (arm64 and amd64)
CLI_IMAGE = "public.ecr.aws/aws-cli/aws-cli@sha256:7a77ccb39e3272191adbf905c50db8c127db88fd79454911a41a6b1c0e419e9b"
PAUSE = float(os.environ.get("LEGACY_PAUSE", "10"))    # seconds between looks at a task, its log, or IAM
LIMIT = int(os.environ.get("LEGACY_LIMIT", "60"))      # looks per wait: 10 minutes, twice the program's deadline
TRUST = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"},
                                                 "Action": "sts:AssumeRole"}]}


def say(text):
    print(f"{datetime.datetime.now(datetime.timezone.utc):%H:%M:%SZ} {text}", flush=True)


def aws(*args):
    return barrier.aws(*args)


def must(what, *args):
    """One call that has to succeed; its text answer."""
    rc, out, err = aws(*args)
    if rc != 0:
        raise Refused(f"{what} failed ({barrier.first_line(err)})")
    return out.strip()


def param_arn(account, name):
    return f"arn:aws:ssm:{REGION}:{account}:parameter{name}"


def param_type(name):
    """The parameter's type, or None when it does not exist. Never its value. A failed read is a refusal."""
    answer = barrier.asked(f"whether {name} exists", "ssm", "describe-parameters", "--parameter-filters",
                           f"Key=Name,Option=Equals,Values={name}")
    found = answer.get("Parameters")
    if not isinstance(found, list) or len(found) > 1 or (found and found[0].get("Name") != name):
        raise Refused(f"the read of whether {name} exists gave another answer")
    return found[0].get("Type") if found else None


# --- the capture role ---------------------------------------------------------------------------------------------------------
def policy(scope_arn):
    """What the role may do: create that one parameter. Overwriting is denied by name; reading, deleting and every
    other parameter are simply not allowed. An advanced SecureString is encrypted under a data key, asked for
    through SSM with the parameter's ARN as the encryption context."""
    return {"Version": "2012-10-17", "Statement": [
        {"Sid": "CreateTheScope", "Effect": "Allow", "Action": "ssm:PutParameter", "Resource": scope_arn},
        {"Sid": "NeverOverwrite", "Effect": "Deny", "Action": "ssm:PutParameter", "Resource": "*",
         "Condition": {"StringEquals": {"ssm:Overwrite": "true"}}},
        {"Sid": "ItsDataKey", "Effect": "Allow", "Action": "kms:GenerateDataKey", "Resource": "*",
         "Condition": {"StringEquals": {"kms:ViaService": f"ssm.{REGION}.amazonaws.com",
                                        "kms:EncryptionContext:PARAMETER_ARN": scope_arn}}}]}


def decision(role_arn, action, resource, context):
    args = ["iam", "simulate-principal-policy", "--policy-source-arn", role_arn, "--action-names", action,
            "--resource-arns", resource, "--query", "EvaluationResults[0].EvalDecision", "--output", "text"]
    if context:
        args += ["--context-entries"] + [f"ContextKeyName={key},ContextKeyValues={value},ContextKeyType=string"
                                         for key, value in context.items()]
    rc, out, _ = aws(*args)
    return out.strip() if rc == 0 and out.strip() in ("allowed", "implicitDeny", "explicitDeny") else None


def proofs(account, scope_arn):
    """[(wanted decision, action, resource, context)]: what IAM's simulator must say of the role."""
    via = {"kms:ViaService": f"ssm.{REGION}.amazonaws.com"}
    other = param_arn(account, f"/{PROJECT}/DATABASE_URL")
    return [
        ("allowed", "ssm:PutParameter", scope_arn, {"ssm:Overwrite": "false"}),
        ("explicitDeny", "ssm:PutParameter", scope_arn, {"ssm:Overwrite": "true"}),
        ("denied", "ssm:PutParameter", other, {"ssm:Overwrite": "false"}),
        ("denied", "ssm:PutParameter", param_arn(account, MARKER), {"ssm:Overwrite": "false"}),
        ("denied", "ssm:GetParameter", scope_arn, {}), ("denied", "ssm:GetParameters", scope_arn, {}),
        ("denied", "ssm:GetParametersByPath", scope_arn, {}), ("denied", "ssm:DeleteParameter", scope_arn, {}),
        ("denied", "ssm:GetParameter", other, {}),
        ("allowed", "kms:GenerateDataKey", "*", {**via, "kms:EncryptionContext:PARAMETER_ARN": scope_arn}),
        ("denied", "kms:GenerateDataKey", "*", {**via, "kms:EncryptionContext:PARAMETER_ARN": other}),
        ("denied", "kms:GenerateDataKey", "*", {"kms:EncryptionContext:PARAMETER_ARN": scope_arn}),
        ("denied", "kms:Decrypt", "*", {**via, "kms:EncryptionContext:PARAMETER_ARN": scope_arn}),
        ("denied", "ecs:DescribeTasks", "*", {}),
    ]


def ensure_role(account, name, scope_arn, pause=time.sleep, made=None):
    """The role as it must be, or Refused: only ECS tasks may take it; it carries this one policy and nothing else;
    and IAM's own simulator gives every decision of proofs(). `made["created"]` is set when this call created it."""
    rc, out, err = aws("iam", "get-role", "--role-name", name, "--output", "json")
    if rc != 0:
        if barrier.code_of(err, "GetRole") != "NoSuchEntity":
            raise Refused(f"whether the role {name} exists could not be read ({barrier.first_line(err)})")
        must(f"creating the role {name}", "iam", "create-role", "--role-name", name, "--assume-role-policy-document",
             json.dumps(TRUST), "--description", "REQ-481: creates the cutover's scope parameter once; removed when the step is done")
        if made is not None:
            made["created"] = True
        say(f"the role {name}: created")
    else:
        say(f"the role {name}: present")
    role = barrier.asked(f"the role {name}", "iam", "get-role", "--role-name", name).get("Role") or {}
    if role.get("AssumeRolePolicyDocument") != TRUST or role.get("Arn") != f"arn:aws:iam::{account}:role/{name}":
        raise Refused(f"the role {name} may be taken by someone else than ECS tasks alone, or is not this account's; it was given nothing")
    attached = barrier.asked("the role's attached policies", "iam", "list-attached-role-policies", "--role-name", name)
    inline = barrier.asked("the role's own policies", "iam", "list-role-policies", "--role-name", name)
    if attached.get("AttachedPolicies") != [] or not set(inline.get("PolicyNames", ["?"])) <= {"capture"} \
            or attached.get("IsTruncated") or inline.get("IsTruncated"):
        raise Refused(f"the role {name} carries another policy; it was given nothing")
    wanted = policy(scope_arn)
    must("setting the role's policy", "iam", "put-role-policy", "--role-name", name, "--policy-name", "capture",
         "--policy-document", json.dumps(wanted))
    stored = barrier.asked("the role's policy", "iam", "get-role-policy", "--role-name", name, "--policy-name", "capture")
    if stored.get("PolicyDocument") != wanted:
        raise Refused("the role's policy does not read back as it was set")
    arn, wrong = role["Arn"], ["nothing was asked"]
    for _ in range(LIMIT):       # IAM takes a few seconds before it simulates a new role or policy
        wrong = []
        for want, action, resource, context in proofs(account, scope_arn):
            got = decision(arn, action, resource, context)
            if not (got == want or (want == "denied" and got in ("implicitDeny", "explicitDeny"))):
                wrong.append(f"{action} on {resource.rsplit('parameter', 1)[-1] or resource} with {context or 'no context'}: {got}, not {want}")
        if not wrong:
            say(f"the role {name} may create {scope_arn.rsplit('parameter', 1)[-1]} and nothing else: proved with IAM's simulator "
                f"({len(proofs(account, scope_arn))} decisions)")
            return arn
        pause(PAUSE)
    raise Refused("the role is not proved limited: " + "; ".join(wrong[:3]))


def remove_role(account, name):
    """The role and its policy, gone; "it does not exist" is the same end. True when IAM then says it is not there.
    Only a role that reads as one this step makes is removed (only ECS tasks may take it, this account's, nothing
    attached, no policy but its one): a role of that name that anyone else made, or that cannot be read, is left
    as it is (a role the step's own check rejected was deleted afterwards)."""
    rc, out, err = aws("iam", "get-role", "--role-name", name, "--output", "json")
    if rc != 0:
        if barrier.code_of(err, "GetRole") == "NoSuchEntity":
            return True
        say(f"the role {name} could not be read ({barrier.first_line(err)}); it is left as it is")
        return False
    try:
        role = json.loads(out).get("Role") or {}
        attached = barrier.asked("the role's attached policies", "iam", "list-attached-role-policies", "--role-name", name)
        inline = barrier.asked("the role's own policies", "iam", "list-role-policies", "--role-name", name)
    except (ValueError, AttributeError, Refused):
        say(f"the role {name} could not be read; it is left as it is")
        return False
    if role.get("AssumeRolePolicyDocument") != TRUST or role.get("Arn") != f"arn:aws:iam::{account}:role/{name}" \
            or attached.get("AttachedPolicies") != [] or not set(inline.get("PolicyNames", ["?"])) <= {"capture"} \
            or attached.get("IsTruncated") or inline.get("IsTruncated"):
        say(f"the role {name} does not read as one this step made (its trust or its policies are others); it is left as it is")
        return False
    for call in (("delete-role-policy", "--role-name", name, "--policy-name", "capture"), ("delete-role", "--role-name", name)):
        rc, _, err = aws("iam", *call)
        if rc != 0 and barrier.code_of(err, {"delete-role-policy": "DeleteRolePolicy", "delete-role": "DeleteRole"}[call[0]]) != "NoSuchEntity":
            say(f"the role {name} could not be removed ({barrier.first_line(err)})")
            return False
    rc, _, err = aws("iam", "get-role", "--role-name", name)
    return rc != 0 and barrier.code_of(err, "GetRole") == "NoSuchEntity"


# --- one disposable task ----------------------------------------------------------------------------------------------------------
def listing(what, key, *args):
    """A list ECS or the logs give, as strings. An answer without it is a failed read, never an empty list."""
    found = barrier.asked(what, *args).get(key)
    if not isinstance(found, list) or not all(isinstance(one, str) for one in found):
        raise Refused(f"{what}: the answer does not list them")
    return found


def family_tasks(account, family, known):
    """({arn: task}, {arn: reason}) for a run's tasks. `known` is the one set of that run's tasks ever seen in this
    invocation: every reader adds what its listings show to it, before anything is described, and asks about all of
    it by name. A listing that shows nothing takes no known task away (ECS lists a
    started task only some time after it has started it), and no reader keeps a view of its own."""
    form = barrier.task_form(account)
    for desired in ("RUNNING", "STOPPED"):
        listed = listing("the run's tasks", "taskArns", "ecs", "list-tasks", "--cluster", PROJECT, "--family", family,
                         "--desired-status", desired)
        known.update(arn for arn in listed if form.fullmatch(arn))
        if not all(form.fullmatch(arn) for arn in listed):
            raise Refused("the listing named something that is not a task of this cluster")
    return barrier.described(sorted(known)) if known else ({}, {})


def unsettled(tasks, failures):
    """The tasks that are not seen stopped: still in some other state, or ones ECS cannot describe (unknown, not gone)."""
    return ([f"{arn.rsplit('/', 1)[1]} {task['lastStatus']}" for arn, task in sorted(tasks.items()) if task["lastStatus"] != "STOPPED"]
            + [f"{arn.rsplit('/', 1)[1]} not described ({reason})" for arn, reason in sorted(failures.items())])


def left_of(account, family, known):
    """What of a run ECS and the logs still hold, one line each; a read that fails is named, never taken for absence."""
    left = []
    try:
        open_ = unsettled(*family_tasks(account, family, known))
        if open_:
            left.append(f"tasks not seen stopped: {', '.join(open_)}")
    except Refused:
        left.append("tasks (unreadable)")
    for status in ("ACTIVE", "INACTIVE"):
        try:   # ECS matches the WHOLE family name here
            found = listing("its task definitions", "taskDefinitionArns", "ecs", "list-task-definitions", "--family-prefix",
                            family, "--status", status)
            if found:
                left.append(f"task definitions {status}: {len(found)}")
        except Refused:
            left.append(f"task definitions {status} (unreadable)")
    try:
        groups = barrier.asked("its log", "logs", "describe-log-groups", "--log-group-name-prefix", f"/ecs/{family}").get("logGroups")
        if not isinstance(groups, list):
            raise Refused("its log: the answer does not list them")
        if groups:
            left.append(f"log group: {len(groups)}")
    except Refused:
        left.append("log group (unreadable)")
    return left


def remove(account, family, stop, known, pause=time.sleep, settle=False):
    """A run's task definition and log, removed only once every task of it is seen STOPPED: the listed ones and the
    known ones (the run's one set, which this adds to), each described. `stop` stops them first (this run's own).
    `settle`: a run of which no task is known and none is listed is given the time of the rule for a task ECS does
    not show (three askings over MISSING_SPAN_S) before that counts as no task. True only when it was removed."""
    asked_empty = 0
    for _ in range(LIMIT):
        try:
            tasks, failures = family_tasks(account, family, known)
        except Refused:
            return False
        if settle and not known:
            asked_empty += 1
            if asked_empty < barrier.MISSING_CHECKS:
                pause(barrier.MISSING_SPAN_S / (barrier.MISSING_CHECKS - 1))
                continue
        open_ = unsettled(tasks, failures)
        if not open_:
            break
        if not stop:
            return False
        for arn, task in tasks.items():
            if task["lastStatus"] != "STOPPED":
                aws("ecs", "stop-task", "--cluster", PROJECT, "--task", arn, "--reason", "end-legacy-runs cleanup")
        pause(PAUSE)
    else:
        return False
    try:
        for status in ("ACTIVE", "INACTIVE"):
            for td in listing("its task definitions", "taskDefinitionArns", "ecs", "list-task-definitions",
                              "--family-prefix", family, "--status", status):
                if status == "ACTIVE":
                    aws("ecs", "deregister-task-definition", "--task-definition", td)
                aws("ecs", "delete-task-definitions", "--task-definitions", td)
    except Refused:
        return False
    aws("logs", "delete-log-group", "--log-group-name", f"/ecs/{family}")
    return True


def run_task(account, kind, image, entry, text, env, secrets, role_arn, pause=time.sleep, state=None):
    """One task from start to its removal: (the container's exit code, its log's lines). The definition holds the
    program's text, plain settings and the names of parameters; never a value of one. What the run made is removed
    only after its task, known by its own ARN, is seen STOPPED; when the start's answer was lost, the task may be
    running, and everything is kept for --cleanup."""
    family = f"{PREFIX}-{kind}-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}-{os.getpid()}-{random.randrange(10**6)}"
    exec_arn = must("reading the execution role", "iam", "get-role", "--role-name", f"{PROJECT}-exec-role", "--query", "Role.Arn", "--output", "text")
    subnets = must("reading the subnets", "elbv2", "describe-load-balancers", "--names", f"{PROJECT}-alb", "--query",
                   "LoadBalancers[0].AvailabilityZones[].SubnetId", "--output", "text").split()
    group = must("reading the task security group", "ec2", "describe-security-groups", "--filters",
                 f"Name=group-name,Values={PROJECT}-task-sg", "--query", "SecurityGroups[0].GroupId", "--output", "text")
    if not exec_arn.startswith("arn:aws:iam::") or not subnets or not group.startswith("sg-"):
        raise Refused("the execution role, the subnets or the task security group did not read as such")
    definition = {"family": family, "requiresCompatibilities": ["FARGATE"], "networkMode": "awsvpc", "cpu": "256", "memory": "1024",
                  "runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"}, "executionRoleArn": exec_arn,
                  "containerDefinitions": [{
                      "name": "legacy", "image": image, "essential": True, "entryPoint": entry, "command": [text],
                      "environment": [{"name": key, "value": value} for key, value in sorted(env.items())],
                      "secrets": [{"name": key, "valueFrom": param_arn(account, name)} for key, name in sorted(secrets.items())],
                      "logConfiguration": {"logDriver": "awslogs", "options": {
                          "awslogs-group": f"/ecs/{family}", "awslogs-region": REGION, "awslogs-stream-prefix": "legacy"}}}]}
    if role_arn:
        definition["taskRoleArn"] = role_arn
    say(f"### the task {family} ###")
    asked_to_start, started = False, None
    state = {} if state is None else state
    state["settled"] = False   # true only once this run's task is known ended and what it made is removed
    try:
        must("making the task's log", "logs", "create-log-group", "--log-group-name", f"/ecs/{family}")
        td = must("registering the task definition", "ecs", "register-task-definition", "--cli-input-json", json.dumps(definition),
                  "--query", "taskDefinition.taskDefinitionArn", "--output", "text")
        asked_to_start = True
        task = must("starting the task", "ecs", "run-task", "--cluster", PROJECT, "--task-definition", td, "--count", "1",
                    "--capacity-provider-strategy", "capacityProvider=FARGATE,weight=1", "--network-configuration",
                    f"awsvpcConfiguration={{subnets=[{','.join(subnets)}],securityGroups=[{group}],assignPublicIp=ENABLED}}",
                    "--query", "tasks[0].taskArn", "--output", "text")
        if not barrier.task_form(account).fullmatch(task):
            raise Refused("the task's start was not confirmed")
        started = task
        status, found = "unread", {}
        for _ in range(LIMIT):
            try:
                found = barrier.described([task])[0].get(task, {})
                status = found.get("lastStatus", "unread")
            except Refused:
                status = "unreadable"
            if status == "STOPPED":
                break
            pause(PAUSE)
        if status != "STOPPED":
            raise Refused(f"the task did not stop in time (last status: {status}); what it did is unknown")
        code = (found.get("containers") or [{}])[0].get("exitCode")
        lines = []
        for _ in range(LIMIT):   # the log can arrive a few seconds after the task stops
            rc, out, _ = aws("logs", "get-log-events", "--log-group-name", f"/ecs/{family}", "--log-stream-name",
                             f"legacy/legacy/{task.rsplit('/', 1)[1]}", "--start-from-head", "--output", "json")
            lines = [e.get("message", "") for e in json.loads(out).get("events", [])] if rc == 0 and out.strip() else []
            if any(re.match(r"(LEGACY|PROOF) done ", line) for line in lines):
                break
            pause(PAUSE)
        say(f"the task stopped; the container's exit code: {code}")
        for line in lines:
            print("  " + line, flush=True)
        return code, lines
    finally:
        if asked_to_start and started is None:
            say(f"the start of {family}'s task was not confirmed: it may be running. Its task definition and log are KEPT; "
                "once it has ended: make end-legacy-runs ARGS=--cleanup")
        else:
            known = {started} if started else set()
            remove(account, family, stop=True, known=known, pause=pause)
            left = left_of(account, family, known)
            state["settled"] = not left
            say(f"LEFT BEHIND by {family}: {'; '.join(left)}; remove it with: make end-legacy-runs ARGS=--cleanup" if left
                else "removed what the task made in ECS and the logs (checked): its task stopped, no log, no task definition left")


def app_image(account, digest):
    return f"{account}.dkr.ecr.{REGION}.amazonaws.com/{PROJECT}@{digest}"


def program_text():
    return (HERE / "end_legacy_runs_task.py").read_text(encoding="utf-8")


def done(code, lines, *needed):
    return code == 0 and "LEGACY done rc=0" in lines and all(any(line.startswith(need) for line in lines) for need in needed)


# --- the step ---------------------------------------------------------------------------------------------------------------------
def stored_scope(digest):
    """The stored scope, read with the operator's credentials and checked as the task checks it. Its ids stay here."""
    answer = barrier.asked("the stored scope", "ssm", "get-parameter", "--name", SCOPE, "--with-decryption").get("Parameter") or {}
    if answer.get("Type") != "SecureString" or answer.get("Name") != SCOPE:
        raise Refused(f"{SCOPE} is not a SecureString; no row was changed")
    try:
        return program.read_scope(answer.get("Value"), digest)
    except program.Stop as stop:
        raise Refused(f"{stop}. A stored scope is never replaced by this step: read why it is there before anything is done by hand") from None


def step(digest, check, root, pause=time.sleep):
    account = must("reading the account", "sts", "get-caller-identity", "--query", "Account", "--output", "text")
    if not re.fullmatch(r"\d{12}", account):
        raise Refused("the account did not read as one")
    if not check and param_type(MARKER) is not None:
        say(f"DONE before: the cutover is finished ({MARKER} exists); nothing to do")
        return 0
    say("### the barrier (nothing is changed) ###")
    barrier.prove(account, digest, root, say=say, sleep=pause, write=not check)
    proved_at = f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
    say(f"the barrier is proved at {proved_at}")
    if check:
        code, lines = run_task(account, "check", app_image(account, digest), ["python", "-u", "-c"], program_text(),
                               {"LEGACY_MODE": "check"}, {"DATABASE_URL": f"/{PROJECT}/DATABASE_URL"}, None, pause)
        if not done(code, lines, "LEGACY check: "):
            raise Refused("the check's task did not end as it should; see its lines above")
        say("CHECKED: the barrier is proved and the rows were counted; nothing was stored and nothing changed")
        return 0
    say(f"### the scope {SCOPE} ###")
    capture, made = {"settled": False}, {}
    if param_type(SCOPE) is None:
        role_arn = ensure_role(account, ROLE, param_arn(account, SCOPE), pause, made)
        code, lines = run_task(account, "capture", app_image(account, digest), ["python", "-u", "-c"], program_text(),
                               {"LEGACY_MODE": "capture", "LEGACY_IMAGE": digest, "LEGACY_PROVED_AT": proved_at,
                                "LEGACY_PARAM": SCOPE, "LEGACY_REGION": REGION},
                               {"DATABASE_URL": f"/{PROJECT}/DATABASE_URL"}, role_arn, pause, capture)
        if not done(code, lines, "LEGACY capture: "):    # a lost answer, a refusal, a task that failed: what is stored decides
            say("the capture's task did not confirm its write; the stored scope decides")
    else:
        say("a scope is stored: it is used as it is, never replaced")
    if param_type(SCOPE) is None:
        raise Refused("no scope is stored; no row was changed. Run this again")
    scope = stored_scope(digest)
    say(f"the stored scope: {len(scope['runs'])} row(s), of this image, read on the database {scope['database']}, "
        f"its barrier proved at {scope.get('proved_at')}")
    code, lines = run_task(account, "write", app_image(account, digest), ["python", "-u", "-c"], program_text(),
                           {"LEGACY_MODE": "write", "LEGACY_IMAGE": digest},
                           {"DATABASE_URL": f"/{PROJECT}/DATABASE_URL", "LEGACY_SCOPE": SCOPE}, None, pause)
    if not done(code, lines, "LEGACY read back: ", "LEGACY ended: no listed row reads running with no owner"):
        raise Refused("the rows were not all ended and read back; see the task's lines above. The cutover is NOT finished: run this again")
    read_back = next(line for line in lines if line.startswith("LEGACY read back: "))[len("LEGACY read back: "):]
    rc, _, err = aws("ssm", "put-parameter", "--name", MARKER, "--type", "String", "--no-overwrite", "--value",
                     json.dumps({"image": digest, "finished_at": f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
                                 "rows": len(scope["runs"]), "read_back": read_back}, sort_keys=True),
                     "--description", "REQ-481: make end-legacy-runs ended the rows from before the cutover; deploys stop writing old tasks down")
    if rc != 0 and barrier.code_of(err, "PutParameter") != "ParameterAlreadyExists":
        say(f"the marker's write did not confirm ({barrier.first_line(err)})")
    if param_type(MARKER) != "String":
        raise Refused(f"the rows are ended and read back, and the marker {MARKER} could not be written: run this again (it ends nothing twice)")
    # The role goes here only when this run knows every task that ever had it: this run created the role, started its
    # one capture task and saw that task ended. A role that was there before may serve a capture task of an earlier
    # attempt, and no listing proves there is none: it is kept for --cleanup.
    if made.get("created") and capture["settled"]:
        say(f"the role {ROLE}: removed" if remove_role(account, ROLE)
            else f"the role {ROLE} is still there: remove it with make end-legacy-runs ARGS=--cleanup")
    else:
        say(f"the role {ROLE} is KEPT: this run did not make it, or its capture task is not known ended, so a capture task "
            "may still hold it; when none runs any more: make end-legacy-runs ARGS=--cleanup")
    say(f"DONE: {read_back}. The cutover of REQ-481 is finished ({MARKER}); deploys no longer write tasks down.")
    return 0


# --- the rehearsal of the capture role ---------------------------------------------------------------------------------------------
PROOF = r'''set -u
code() { sed -n 's/.*An error occurred (\([A-Za-z0-9.]*\)) when calling the \([A-Za-z]*\) operation.*/\1/p' "$1" | head -n 1; }
try() { what=$1; shift; if "$@" >/dev/null 2>/tmp/err; then echo "PROOF $what: allowed"; else echo "PROOF $what: $(code /tmp/err)"; fi; }
try "create" aws ssm put-parameter --name "$P" --type SecureString --tier Advanced --value proof --no-overwrite
try "create again" aws ssm put-parameter --name "$P" --type SecureString --tier Advanced --value proof --no-overwrite
try "overwrite" aws ssm put-parameter --name "$P" --type SecureString --tier Advanced --value other --overwrite
try "another name" aws ssm put-parameter --name "$P-other" --type SecureString --tier Advanced --value proof --no-overwrite
try "read" aws ssm get-parameter --name "$P" --with-decryption
try "delete" aws ssm delete-parameter --name "$P"
echo "PROOF done rc=0"
'''
PROVED = {"create": "allowed", "create again": "ParameterAlreadyExists", "overwrite": "AccessDeniedException",
          "another name": "AccessDeniedException", "read": "AccessDeniedException", "delete": "AccessDeniedException"}


def prove_role(pause=time.sleep):
    """The capture role's policy, on a proof parameter, with real calls from a task that has taken the role. Every
    rehearsal has a role and a parameter of its own name, and alters and removes nothing else: an earlier rehearsal
    whose task may still run keeps its role and that role's policy whatever a later one does.
    Its own role goes only when this rehearsal made it and its task, if one was asked for, is known ended."""
    account = must("reading the account", "sts", "get-caller-identity", "--query", "Account", "--output", "text")
    mark = f"{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}-{random.randrange(10**6)}"
    name, role = f"/{PROJECT}/cutover/proof-{mark}", PROOF_ROLES + mark
    say(f"### the rehearsal: the role {role}, of the capture role's policy, for {name} ###")
    rc, _, err = aws("iam", "get-role", "--role-name", role)
    if rc == 0 or barrier.code_of(err, "GetRole") != "NoSuchEntity":
        raise Refused(f"a role named {role} exists already, or whether it does could not be read; nothing was made or changed. Run this again")
    state, made, gone = {"settled": True}, {}, False   # until a task is asked for, there is none that could use the role
    try:
        role_arn = ensure_role(account, role, param_arn(account, name), pause, made)
        code, lines = run_task(account, "proof", CLI_IMAGE, ["sh", "-c"], PROOF, {"P": name, "AWS_DEFAULT_REGION": REGION}, {}, role_arn, pause, state)
        got = dict(line[len("PROOF "):].split(": ", 1) for line in lines if line.startswith("PROOF ") and ": " in line)
        kind = param_type(name)
    finally:
        if state["settled"] and made.get("created"):
            for one in (name, name + "-other"):
                aws("ssm", "delete-parameter", "--name", one)
            gone = remove_role(account, role) and param_type(name) is None and param_type(name + "-other") is None
            say("removed the proof's parameter and role (checked)" if gone else
                f"LEFT BEHIND: the proof's parameter {name} or the role {role}; remove them with make end-legacy-runs ARGS=--cleanup")
        elif made.get("created"):   # its task is not known ended: the role and the parameter it may be using stay
            say(f"the proof's task is not known ended, so its parameter {name} and the role {role} are KEPT; "
                "once it has ended: make end-legacy-runs ARGS=--cleanup")
    if code != 0 or got != PROVED or kind != "SecureString":
        raise Refused(f"the role is NOT proved by real calls: wanted {PROVED}, got {got} (the parameter's type: {kind})")
    say("PROVED: with the role, a task created the advanced SecureString once; a second create, an overwrite, another name, "
        "a read and a delete were refused as they must be")
    return 0 if gone else 1


# --- a fence an earlier run left raised --------------------------------------------------------------------------------------------
def resolve(arns):
    """The operator's explicit word about attempts that left their fences raised (cutover_barrier.py): these are the
    tasks those attempts saw and did not write down. They are written down now, read back, and only then are the
    fences that stood when this began lowered, each by its own name. What the operator must have established before
    saying so is in OPERATIONS; a current listing is not it."""
    account = must("reading the account", "sts", "get-caller-identity", "--query", "Account", "--output", "text")
    raised = barrier.fences()
    if not raised:
        say("no fence is raised; nothing to resolve, and nothing was written")
        return 0
    form = barrier.task_form(account)
    if not all(form.fullmatch(arn) for arn in arns):
        raise Refused("one of these is not the ARN of a task of this cluster; nothing was written and the fences stay raised")
    for arn in arns:
        barrier.write_down(arn, barrier.SEEN)
    stored = barrier.record(account, barrier.RECORD) + barrier.record(account, barrier.SEEN)
    if not all(arn in stored for arn in arns):
        raise Refused("a named task does not read back from the records; the fences stay raised")
    for name in sorted(raised):
        barrier.lower_fence(name)
    say(f"RESOLVED: {len(raised)} fence(s) lowered ({', '.join(f'{name.rsplit(chr(47), 1)[1]} raised at {since}' for name, since in sorted(raised.items()))}); "
        f"{len(arns)} task(s) named and written down ({', '.join(arn.rsplit('/', 1)[1] for arn in arns) or 'none named'}). "
        "The step asks about each of them by name from now on")
    return 0


def proof_roles():
    """The names of the rehearsals' roles that exist."""
    answer = barrier.asked("the account's roles", "iam", "list-roles")
    roles = answer.get("Roles")
    if not isinstance(roles, list) or answer.get("IsTruncated") or not all(isinstance(r, dict) and isinstance(r.get("RoleName"), str) for r in roles):
        raise Refused("the account's roles: the answer does not list them whole")
    return sorted(r["RoleName"] for r in roles if r["RoleName"].startswith(PROOF_ROLES))


# --- status and cleanup ---------------------------------------------------------------------------------------------------------------
def status():
    account = must("reading the account", "sts", "get-caller-identity", "--query", "Account", "--output", "text")
    for what, read in (("marker " + MARKER, lambda: param_type(MARKER) or "missing"),
                       ("scope " + SCOPE, lambda: param_type(SCOPE) or "missing"),
                       ("old tasks written down", lambda: str(len(barrier.record(account)))),
                       ("attempts' fences raised under " + barrier.FENCES, lambda: (lambda n: f"{n} (see --resolve)" if n else "none")(len(barrier.fences())))):
        try:
            print(f"{what}: {read()}")
        except Refused as refused:
            print(f"{what}: unreadable ({refused})")
    rc, _, err = aws("iam", "get-role", "--role-name", ROLE)
    print(f"role {ROLE}: " + ("present" if rc == 0 else "missing" if barrier.code_of(err, "GetRole") == "NoSuchEntity"
                              else f"unreadable ({barrier.first_line(err)})"))
    try:
        print(f"rehearsals' roles ({PROOF_ROLES}*): {', '.join(proof_roles()) or 'none'}")
    except Refused as refused:
        print(f"rehearsals' roles: unreadable ({refused})")
    return 0


def cleanup(pause=time.sleep):
    """What interrupted runs left. A run's definition and log go only when its tasks are seen stopped (a run that
    shows no task at all is given the time of the rule first); the roles and the proof's parameters go only when no
    run is left that could still be using them."""
    account = must("reading the account", "sts", "get-caller-identity", "--query", "Account", "--output", "text")
    families = listing("the runs' task definitions", "families", "ecs", "list-task-definition-families", "--family-prefix",
                       f"{PREFIX}-", "--status", "ALL")
    groups = barrier.asked("the runs' logs", "logs", "describe-log-groups", "--log-group-name-prefix", f"/ecs/{PREFIX}-").get("logGroups")
    if not isinstance(groups, list):
        raise Refused("the runs' logs: the answer does not list them")
    logs = [g.get("logGroupName", "")[len("/ecs/"):] for g in groups if isinstance(g, dict)]
    bad = 0
    for family in sorted(set(families) | set(logs)):
        known = set()   # the run's one set: this look, the look at what is left and the removal's polls all add to it
        try:
            family_tasks(account, family, known)
        except Refused:
            say(f"LEFT BEHIND by {family}: its tasks could not be read")
            bad += 1
            continue
        if not left_of(account, family, known):
            continue
        remove(account, family, stop=False, known=known, pause=pause, settle=True)
        left = left_of(account, family, known)
        say(f"LEFT BEHIND by {family}: {'; '.join(left)}" if left else f"{family}: removed (checked)")
        bad += bool(left)
    if bad:
        say("something of a run is left, so the roles and the proof's parameters are KEPT: a task that has not stopped ends by "
            "itself; run this again afterwards")
        return 1
    # The roles' consumers are asked for once more across the whole cluster, by what each task itself reports: no run's
    # definition or log being left is not proof that no task of such a run is.
    try:
        tasks, failures = barrier.cluster_tasks(account)
        alive = sorted(arn for arn, task in tasks.items() if task["lastStatus"] != "STOPPED"
                       and (not isinstance(task.get("taskDefinitionArn"), str) or f":task-definition/{PREFIX}-" in task["taskDefinitionArn"]))
        alive += sorted(failures)
    except Refused as refused:
        say(f"the cluster's tasks could not be read ({refused}), so the roles and the proof's parameters are KEPT; run this again")
        return 1
    if alive:
        say(f"{len(alive)} task(s) of the step's runs are not seen stopped, or cannot be described "
            f"({', '.join(arn.rsplit('/', 1)[1] for arn in alive)}), so the roles and the proof's parameters are KEPT; run this again afterwards")
        return 1
    for name in [ROLE] + proof_roles():
        if not remove_role(account, name):
            bad += 1
    proofs_left = [p.get("Name") for p in barrier.asked("the proof parameters", "ssm", "describe-parameters", "--parameter-filters",
                                                        f"Key=Name,Option=BeginsWith,Values=/{PROJECT}/cutover/proof-").get("Parameters", [])]
    for name in proofs_left:
        aws("ssm", "delete-parameter", "--name", name)
        bad += param_type(name) is not None
    say("nothing of a run is left; the roles are gone" if not bad else "a role or a proof parameter could not be removed; run this again")
    return 1 if bad else 0


def main(argv):
    usage = ("usage: end_legacy_runs.py sha256:<digest> | --check sha256:<digest> | --prove-role | --status | --cleanup"
             " | --resolve [<task ARN> ...]")
    try:
        if argv == ["--status"]:
            return status()
        if argv == ["--cleanup"]:
            return cleanup()
        if argv == ["--prove-role"]:
            return prove_role()
        if argv[:1] == ["--resolve"] and not any(a.startswith("-") for a in argv[1:]):
            return resolve(argv[1:])
        if len(argv) == 2 and argv[0] == "--check":
            return step(argv[1], True, HERE.parents[1])
        if len(argv) == 1 and not argv[0].startswith("-"):
            return step(argv[0], False, HERE.parents[1])
    except Refused as refused:
        say(f"NOT DONE: {refused}")
        return 1
    print(usage, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
