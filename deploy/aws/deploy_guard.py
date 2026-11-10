"""REQ-594 phase 2: the deploy guard (the protection on plan, revision 2, section 7).

deploy-fargate.sh runs this after its read-only pre-flight and before anything changes. A deploy replaces the running
task, and task protection stays off until step 6, so a run in progress on that task ends. The guard lets the deploy go
on only on a positive answer that no run is in progress:
- no ECS service, no cluster or no running task: a deploy ends no run, and a first deploy has no record.
  A failed or partial ECS read is unknown;
- otherwise the reconciler's record. The guard reads it, invokes the reconciler once and reads the record that run
  wrote (G4). That record counts only when it is newer than the one before and Lambda's time of the run lies between
  this machine's send and receive times, with 30 s either side. It must show an observation that read the item and
  ECS, one attributable task, quiescence answered 200, and the three work counts well formed and empty (G1).
Work refuses, naming the counts. Anything else is unknown and refuses, naming the cause, then
`make setup-lifecycle ARGS=--status`, and the override last (G6). The guard's own failure is unknown too. --end-runs goes on and prints what it saw, unknown as unknown, saying that a run in progress may be
ended. The look is not a lock: a run that starts after it is still ended, and the message on going on
says so (G5).

Usage: deploy_guard.py PROJECT REGION [--end-runs]. Exit 0: go on. Exit 1: refused, or wrong arguments; the guard's own
failure is never taken for "no work". Standard library only; it calls the aws command, for which the tests put a
stand-in on PATH.
"""
import datetime
import json
import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KEY = '{"pk": {"S": "app"}}'
CLOCK_SKEW = 30   # seconds either side of this machine's send and receive times
WORK_KEYS = {"admission_held": bool, "browser_reserved": bool, "run_tasks": int}   # backend/control.py work()
STATUS = "make setup-lifecycle ARGS=--status"
OVERRIDE = '--end-runs (make deploy-app ARGS="<the same arguments> --end-runs")'


def aws(*args):
    """(exit status, out, err) of one aws call; a call that cannot run is a failure, never an answer."""
    try:
        r = subprocess.run(["aws", *args], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", type(exc).__name__
    return r.returncode, r.stdout, r.stderr


def first_line(text):
    return (text.strip().splitlines() or ["no answer"])[0][:200]


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


SERVICE_STATES = ("ACTIVE", "DRAINING", "INACTIVE")   # ECS's service states


def service_state(rc, out, err):
    """("none" | "idle" | "running" | "unknown", why) from describe-services, asked for one service, as the AWS CLI
    prints it in JSON. Only ECS's explicit answers say that nothing runs: the cluster not
    found; the one name answered MISSING; or the one service, in a known state, with a well-formed running count of 0.
    An answer that is partial, contradictory or of another shape is unknown, and a draining service with running tasks
    is running, never "no service"."""
    if rc != 0:
        if "ClusterNotFoundException" in err:
            return "none", "no ECS cluster yet"
        return "unknown", f"ECS could not be read ({first_line(err)})"
    try:
        answer = json.loads(out)
    except ValueError:
        return "unknown", "ECS's answer is not JSON"
    if not (isinstance(answer, dict) and isinstance(answer.get("services"), list)
            and isinstance(answer.get("failures"), list)):
        return "unknown", "ECS's answer lacks its list of services or of failures"
    services, failures = answer["services"], answer["failures"]
    if len(services) + len(failures) != 1:
        return "unknown", f"ECS answered {len(services)} service(s) and {len(failures)} failure(s) for one name"
    if failures:
        reason = failures[0].get("reason") if isinstance(failures[0], dict) else None
        if reason == "MISSING":
            return "none", "no ECS service yet"
        return "unknown", f"ECS answered with a failure ({reason})"
    status = services[0].get("status") if isinstance(services[0], dict) else None
    running = services[0].get("runningCount") if isinstance(services[0], dict) else None
    if status not in SERVICE_STATES:
        return "unknown", f"the service's state is not one ECS gives ({status})"
    if not isinstance(running, int) or isinstance(running, bool) or running < 0:
        return "unknown", "the service's running count is unreadable"
    if running > 0:
        return "running", f"the service ({status}) has {running} running task(s)"
    if status == "INACTIVE":
        return "none", "the service is inactive"
    return "idle", "the service has no running task"


def plain(value):
    """A DynamoDB attribute value as plain Python, read as the reconciler reads its record (reconciler.py, plain())."""
    (kind, raw), = value.items()
    if kind in ("S", "BOOL"):
        return raw
    if kind == "N":
        return float(raw) if any(c in raw for c in ".eE") else int(raw)
    if kind == "NULL":
        return None
    if kind == "M":
        return {k: plain(v) for k, v in raw.items()}
    if kind == "L":
        return [plain(v) for v in raw]
    raise ValueError(f"unexpected DynamoDB type {kind}")


def stored_record(out):
    """The dry-run record in get-item's JSON, as plain Python, or None when there is none."""
    item = json.loads(out).get("Item") or {}
    return plain(item["dry_run"]) if "dry_run" in item else None


def judge(before, after, sent, received):
    """("go" | "work" | "unknown", why) from the records read before and after the reconciler's run, and this machine's
    times just before the invocation was sent and just after its answer."""
    if not isinstance(after, dict) or not finite(after.get("at")):
        return "unknown", "the reconciler's run left no readable record"
    previous = before.get("at") if isinstance(before, dict) else None
    if finite(previous) and after["at"] <= previous:
        return "unknown", "the reconciler's run stored no new record (its log says why)"
    if not sent - CLOCK_SKEW <= after["at"] <= received + CLOCK_SKEW:
        off = after["at"] - received if after["at"] > received else sent - after["at"]
        return "unknown", (f"the record's time is {off:.0f} s outside this machine's send and receive times, "
                           "so this machine's clock is off")
    observed = after.get("observed") if isinstance(after.get("observed"), dict) else {}
    service = observed.get("service")
    if observed.get("item") not in ("present", "absent") or not isinstance(service, dict) or "error" in service:
        return "unknown", "the reconciler's observation did not read the item and ECS"
    awake = after.get("awake") if isinstance(after.get("awake"), dict) else {}
    if awake.get("identity") is not True:
        return "unknown", "not one attributable task (an overlap, a deployment, a task starting or ECS's answers disagree)"
    app = observed.get("app") if isinstance(observed.get("app"), dict) else {}
    if app.get("quiescence_status") != 200:
        return "unknown", f"the app's control path did not answer (quiescence answered {app.get('quiescence_status')})"
    work = app.get("work")
    if not isinstance(work, dict) or set(work) != set(WORK_KEYS) or not all(
            type(work[k]) is kind and (kind is not int or work[k] >= 0) for k, kind in WORK_KEYS.items()):
        return "unknown", "the work counts are missing or malformed"
    busy = {k: v for k, v in work.items() if v}
    if busy:
        return "work", ", ".join(f"{k} {json.dumps(v)}" for k, v in sorted(busy.items()))
    return "go", "no admission held, no browser reserved, no run task"


def look(project, region):
    """(verdict, why, the record's time): the reconciler invoked once, and the record its run wrote."""
    lifecycle = f"{project}-lifecycle"   # the reconciler's function and its table (make setup-lifecycle)
    get = ("dynamodb", "get-item", "--table-name", lifecycle, "--region", region, "--key", KEY, "--consistent-read",
           "--projection-expression", "dry_run", "--output", "json")
    rc, out, err = aws(*get)
    if rc != 0:
        if "ResourceNotFoundException" in err:
            return "unknown", f"the lifecycle table {lifecycle} does not exist (make setup-lifecycle)", None
        return "unknown", f"the lifecycle record could not be read ({first_line(err)})", None
    try:
        before = stored_record(out)
    except (ValueError, KeyError, TypeError, AttributeError):
        return "unknown", "the lifecycle record before the run is unreadable", None
    with tempfile.TemporaryDirectory() as work:
        sent = time.time()
        rc, out, err = aws("lambda", "invoke", "--function-name", lifecycle, "--region", region, "--payload", "{}",
                           "--cli-binary-format", "raw-in-base64-out", str(Path(work) / "answer.json"),
                           "--query", "FunctionError", "--output", "text")
        received = time.time()
    if rc != 0:
        if "ResourceNotFoundException" in err:
            return "unknown", f"the reconciler {lifecycle} is not set up (make setup-lifecycle)", None
        return "unknown", f"the reconciler could not be invoked ({first_line(err)})", None
    if out.strip() != "None":
        return "unknown", f"the reconciler's run failed ({out.strip() or 'no answer'})", None
    rc, out, err = aws(*get)
    if rc != 0:
        return "unknown", f"the lifecycle record could not be read after the run ({first_line(err)})", None
    try:
        after = stored_record(out)
    except (ValueError, KeyError, TypeError, AttributeError):
        return "unknown", "the lifecycle record after the run is unreadable", None
    verdict, why = judge(before, after, sent, received)
    return verdict, why, after.get("at") if isinstance(after, dict) else None


def stamp(at):
    """The record's time as HH:MM:SSZ, or None when it is no time a date can hold. It never raises: a record timed
    far outside this machine's clock must still refuse with its cause."""
    if not finite(at):
        return None
    try:
        return datetime.datetime.fromtimestamp(at, datetime.timezone.utc).strftime("%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def decide(verdict, why, at, end_runs):
    """Print the outcome; 0 goes on, 1 refuses."""
    when = stamp(at)
    seen = f"the reconciler's record of {when}" if when else "the reconciler's record"
    if verdict == "go":
        print(f"deploy guard: {seen} shows one task, its quiescence answered, {why}.")
        print("deploy guard: the look is not a lock. A run that starts from now until the new task serves is still "
              "ended by this deploy.")
        return 0
    saw = f"a run is in progress ({seen}: {why})" if verdict == "work" else f"unknown: {why}"
    if end_runs:
        print(f"deploy guard: --end-runs: {saw}. This deploy goes on, and a run in progress may be ended.")
        return 0
    if verdict == "work":
        print(f"deploy guard: {saw}, and this deploy would end it. Nothing was changed. To deploy anyway and end it: "
              f"{OVERRIDE}.", file=sys.stderr)
    else:
        print(f"deploy guard: cannot tell whether a run is in progress: {why}. Nothing was changed. Check the "
              f"reconciler with {STATUS}. Only to deploy anyway, knowing that a run in progress may be ended: "
              f"{OVERRIDE}.", file=sys.stderr)
    return 1


def main(argv):
    if len(argv) not in (2, 3) or (len(argv) == 3 and argv[2] != "--end-runs"):
        print("usage: deploy_guard.py PROJECT REGION [--end-runs]", file=sys.stderr)
        return 1
    project, region, end_runs = argv[0], argv[1], len(argv) == 3
    print("### the deploy guard: is a run in progress? (REQ-594) ###")
    verdict, why = service_state(*aws("ecs", "describe-services", "--cluster", project, "--services", project,
                                      "--region", region, "--output", "json"))
    if verdict in ("none", "idle"):
        print(f"deploy guard: {why}, so this deploy ends no run.")
        return 0
    at = None
    if verdict == "running":
        verdict, why, at = look(project, region)
    return decide(verdict, why, at, end_runs)


def entry(argv):
    """The script's exit status. The guard's own failure is one more thing it cannot tell, never "no work":
    it refuses with its cause, the status command and then the override, and
    --end-runs goes on and says so, as for any unknown. A deploy, an urgent fix included, is never stuck behind a
    defect of the guard with no way on."""
    try:
        return main(argv)
    except Exception as exc:  # noqa: BLE001 - whatever failed, this deploy cannot tell whether a run is in progress
        return decide("unknown", f"the guard itself failed ({type(exc).__name__})", None,
                      len(argv) == 3 and argv[2] == "--end-runs")


if __name__ == "__main__":
    sys.exit(entry(sys.argv[1:]))
