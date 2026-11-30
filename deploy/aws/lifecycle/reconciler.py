"""REQ-594 phase 2, step 3b: TestRobin's lifecycle reconciler, in dry run.

Design: the step 3 design, revision 6 (sections 2, 3 and 6). The app's
lifecycle lives in one DynamoDB item (key pk "app"). Each run observes the item, the ECS service and its
tasks (with their protection) and the app's own answers, and decides the one step it would take towards
the intended state. The origin name's routing record is read from Route 53's listing and never changed
here (the origin name plan, section 4). CloudFront does not use the name before the cutover (step 6),
and it will hold the task's public address, which this step does not read; so routing, and with it a
proven awake (clause 12), is recorded as not yet established.

This module is the dry run, which is all that step 3 builds: it observes and decides and changes nothing.
It writes only the item's `dry_run` attribute: what it observed, what it would do and why, and when. It
never takes the lease, never writes `state`, `transition` or `history`, never calls the app's admission,
drain, handover or end-work, and never changes the desired count or DNS. Its reads are the item, ECS and
the app's two read-only control paths. Readiness is asked only of a task that is already running, so the
dry run never starts anything and never wakes the database.

Unknown is never a decision: a read that fails, answers in part (ECS reports
per-task failures inside successful answers), or disagrees with itself decides nothing, and a missing
protection never counts as "unprotected". When the item cannot be read, its stored record is left as it
was. Silence is never idleness: when the app's control path does not answer, the decision is to do nothing,
and after 30 minutes without an answer the record says that the administrator would be emailed, once per incident.

Until the probe inside the VPC exists (it needs the TLS listener, which waits for step 2's certificate),
the app's answers are read through app.testrobin.ai with the controller's credential: CloudFront adds the
origin header, and these paths are never cached and never count as use. Those answers are attributable
only while exactly one task runs, of one deployment, with nothing pending, on the revision the service
selects; otherwise every task-based decision is nothing (a pending count without
a pending task, or a task of another revision, is a snapshot that disagrees with itself). "Asleep" likewise
needs no task at all and nothing pending.

The operators' intents (the operator plan, revision 4, sections 1 to 5 and 10) live in
their own item. In step 3 the operator commands write `intent#dry-run`, and this dry run reads it: the last operator
intent (`op`: its kind, wake, hold or sleep, its sequence `seq`, its time `at` from the operator's machine, the
caller's ARN `by`, the command's `id`, whether a sleep may end work `force`, and a hold's end `until`), the sequence
of the item, and the hold in force (`hold_until`). The lifecycle item `app` keeps neither a hold nor a pending wake
any more (the design, revision 7). The dry run resolves the intents in its own record only: it keeps its mark
(`marks.op_handled`) there, moves it for what it would resolve as done, refused or expired, and keeps an intent it
would start, or one that waits, pending, since it starts nothing; a sleep then expires. It never reads `intent#live`.

It runs in AWS Lambda (Python 3.13) every minute; the runtime provides boto3, which only handler() imports.
run() takes its clients as arguments, so the tests drive it with stand-ins.
"""
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request

IDLE_SECONDS = 2 * 60 * 60        # REQ-594 clause 5: two hours without use
UNKNOWN_ALERT_SECONDS = 30 * 60   # design section 3: a silent control path emails the administrator once after 30 minutes
HTTP_TIMEOUT = 5.0                # seconds for one of the app's answers, at most
USER_AGENT = "TestRobin-lifecycle/1 (REQ-594)"   # the firewall refuses a request without a User-Agent
CONTROL_HEADER = "X-TestRobin-Control"
KEY = {"pk": {"S": "app"}}
INTENT_KEY = {"pk": {"S": "intent#dry-run"}}           # the operators' item in step 3 (operator plan, section 10)
OP_KINDS = ("wake", "hold", "sleep")
WORK_KEYS = {"admission_held": bool, "browser_reserved": bool, "run_tasks": int}   # backend/control.py work()
SLEEP_VALID_SECONDS = {True: 2 * 60, False: 10 * 60}   # a forced sleep 2 minutes, an unforced one 10 (section 3)
AHEAD_SECONDS = 60                                     # an intent further ahead of this clock is invalid (section 3)
RESOLVED_KEPT = 20                                     # the record keeps the last 20 resolutions (section 2)
SETTINGS = {  # the Lambda's environment, set by the setup script; a missing one stops the run (no silent default)
    "table": "LIFECYCLE_TABLE", "cluster": "ECS_CLUSTER", "service": "ECS_SERVICE", "app_url": "APP_URL",
    "credential_param": "CONTROL_CREDENTIAL_PARAM", "origin_zone": "ORIGIN_ZONE_ID", "origin_name": "ORIGIN_NAME"}
_HEX = re.compile(r"[0-9a-f]{32,}")
# The origin name's routing record (the origin name plan, section 2): one canonical
# string. deploy/aws/setup_origin_name.py holds the same pattern, and a test holds the two equal.
ORIGIN_FORM = re.compile(r'"v=1 rev=(0|[1-9][0-9]*) owner=(setup-[0-9a-f]{16}|[0-9a-f]{32,}) '
                         r'mode=(?:(parked) target=(none|[0-9]{1,3}(?:\.[0-9]{1,3}){3})|(live) target=([0-9]{1,3}(?:\.[0-9]{1,3}){3}))"')
ORIGIN_TTL = 60
ORIGIN_PAGE = 100   # record sets in the one answer the name is read from; more at one name is unreadable
# The one Route 53 request is a single attempt with these limits (the handler builds its client so). Those limits bound
# a connect and each wait for bytes, not the whole request: an answer that keeps arriving in small pieces can last far
# longer. So the request runs in a thread of its own and the
# run waits for it at most their sum, on its own clock, and goes on without it; it is only begun while the
# observation's deadline is at least that far away. The time kept for writing the record is therefore not spent here.
ORIGIN_CONNECT_SECONDS, ORIGIN_READ_SECONDS = 2, 3


def config(env=None):
    """The run's settings from the environment; a missing one stops the run."""
    env = os.environ if env is None else env
    missing = [name for name in SETTINGS.values() if not env.get(name)]
    if missing:
        raise RuntimeError(f"lifecycle reconciler: {', '.join(missing)} not set (REQ-594)")
    cfg = {key: env[name] for key, name in SETTINGS.items()}
    if not cfg["app_url"].startswith("https://"):
        raise RuntimeError("lifecycle reconciler: APP_URL must be an https address (REQ-594 clause 6)")
    cfg["app_url"] = cfg["app_url"].rstrip("/")
    if not re.fullmatch(r"Z[A-Z0-9]+", cfg["origin_zone"]) or not re.fullmatch(r"[a-z0-9.-]+\.", cfg["origin_name"]):
        raise RuntimeError("lifecycle reconciler: ORIGIN_ZONE_ID must be a hosted zone's id and ORIGIN_NAME a lower-case "
                           "name with its final dot (REQ-594 clause 6)")
    return cfg


# --- DynamoDB's typed values, for the attributes the item uses ------------------------------------------

def plain(value):
    """A DynamoDB attribute value as plain Python."""
    (kind, raw), = value.items()
    if kind == "S" or kind == "BOOL":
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


def typed(value):
    """Plain Python as a DynamoDB attribute value."""
    if value is None:
        return {"NULL": True}
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int):
        return {"N": str(value)}
    if isinstance(value, float):
        return {"N": repr(round(value, 3))}
    if isinstance(value, str):
        return {"S": value}
    if isinstance(value, dict):
        return {"M": {k: typed(v) for k, v in value.items()}}
    if isinstance(value, (list, tuple)):
        return {"L": [typed(v) for v in value]}
    raise TypeError(f"cannot store {type(value).__name__}")


# --- what it observes ---------------------------------------------------------------------------------------

def read_item(ddb, cfg):
    """The item as plain Python; an attribute of a type the item does not use is a failed read too."""
    try:
        item = ddb.get_item(TableName=cfg["table"], Key=KEY, ConsistentRead=True).get("Item")
        if not item:
            return {"present": False}
        return {"present": True, **{k: plain(v) for k, v in item.items() if k != "pk"}}
    except Exception as exc:  # noqa: BLE001 - any failure to read is reported by its type
        return {"error": type(exc).__name__}


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _time(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def read_intents(ddb, cfg):
    """The operators' dry-run item: {"seq", "op", "hold_until"}, a sequence of 0 when there is none, or {"error"}.
    A value of another shape is a failed read too, never an intent (operator plan, section 10)."""
    try:
        item = ddb.get_item(TableName=cfg["table"], Key=INTENT_KEY, ConsistentRead=True).get("Item")
        if not item:
            return {"seq": 0, "op": None, "hold_until": None}
        raw = {k: plain(v) for k, v in item.items() if k != "pk"}
    except Exception as exc:  # noqa: BLE001 - any failure to read is reported by its type
        return {"error": type(exc).__name__}
    seq, op, until = raw.get("seq"), raw.get("op"), raw.get("hold_until")
    if not _whole(seq) or seq < 1:
        return {"error": "Malformed: seq"}
    if until is not None and not _time(until):
        return {"error": "Malformed: hold_until"}
    if not (isinstance(op, dict) and op.get("kind") in OP_KINDS and _whole(op.get("seq")) and 1 <= op["seq"] <= seq
            and _time(op.get("at")) and isinstance(op.get("id"), str) and isinstance(op.get("by"), str)):
        return {"error": "Malformed: op"}
    if op["kind"] == "sleep" and not isinstance(op.get("force"), bool):
        return {"error": "Malformed: op.force"}
    if op["kind"] == "hold" and not _time(op.get("until")):
        return {"error": "Malformed: op.until"}
    # The item as the commands write it in one transaction (operator plan, section 3): a hold sets hold_until to at
    # least its asked end, a sleep removes it; a later wake keeps an older hold, expired or not.
    if op["kind"] == "hold" and (until is None or until < op["until"]):
        return {"error": "Malformed: a hold without its hold_until"}
    if op["kind"] == "sleep" and until is not None:
        return {"error": "Malformed: a sleep beside a hold_until"}
    return {"seq": seq, "op": op, "hold_until": until}


def _address(task):
    for attachment in task.get("attachments") or []:
        if attachment.get("type") == "ElasticNetworkInterface":
            for detail in attachment.get("details") or []:
                if detail.get("name") == "privateIPv4Address":
                    return detail.get("value")
    return None


PROTECTION_BATCH = 10   # GetTaskProtection reads at most 10 tasks per call


class Unknown(Exception):
    """A read that answered without the whole truth: per-task failures, missing tasks, or counts that disagree."""


def read_ecs(ecs, cfg):
    """(service, tasks): the service's counts and task definition, and its tasks that ECS wants running. Any
    failure, partial answer or disagreement makes the whole observation unknown:
    ECS reports per-task failures inside successful answers, and a missing protection is not "unprotected"."""
    try:
        answer = ecs.describe_services(cluster=cfg["cluster"], services=[cfg["service"]])
        active = [s for s in answer.get("services") or [] if s.get("status") == "ACTIVE"]
        if answer.get("failures") or len(active) != 1:
            raise Unknown("the service is missing or its read failed")
        s = active[0]
        service = {"desired": s["desiredCount"], "running": s["runningCount"], "pending": s["pendingCount"],
                   "task_definition": s["taskDefinition"], "deployments": len(s.get("deployments") or [])}
        listed = ecs.list_tasks(cluster=cfg["cluster"], serviceName=cfg["service"], desiredStatus="RUNNING")
        arns = listed.get("taskArns") or []
        if listed.get("nextToken") or len(arns) > PROTECTION_BATCH:
            raise Unknown(f"more tasks than one read covers ({len(arns)}+)")
        tasks = []
        if arns:
            described = ecs.describe_tasks(cluster=cfg["cluster"], tasks=arns)
            shield = ecs.get_task_protection(cluster=cfg["cluster"], tasks=arns)
            if described.get("failures") or shield.get("failures"):
                reasons = [f.get("reason") for f in (described.get("failures") or []) + (shield.get("failures") or [])]
                raise Unknown(f"per-task failures: {', '.join(str(r) for r in reasons)}")
            found = {t["taskArn"]: t for t in described.get("tasks") or []}
            protected = {p["taskArn"]: p for p in shield.get("protectedTasks") or []}
            if set(found) != set(arns) or set(protected) != set(arns):
                raise Unknown("not every listed task was described and its protection read")
            for arn in arns:
                t, p = found[arn], protected[arn]
                until = p.get("expirationDate")
                tasks.append({"arn": arn, "revision": t.get("taskDefinitionArn"), "status": t.get("lastStatus"),
                              "health": t.get("healthStatus"), "address": _address(t),
                              "protected": p.get("protectionEnabled") is True,
                              "protected_until": until.timestamp() if hasattr(until, "timestamp") else until})
        if sum(1 for t in tasks if t["status"] == "RUNNING") != service["running"]:
            raise Unknown(f"the service counts {service['running']} running tasks, the task reads another number")
    except Unknown as exc:
        return {"error": f"Unknown: {exc}"}, []
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__}, []
    return service, tasks


def _plain_set(s, kind):
    """The one value of a plain record set of that type with the origin's TTL, else None: a weighted set, an alias,
    several values or another TTL is not the record the plan describes."""
    records = s.get("ResourceRecords")
    if set(s) != {"Name", "Type", "TTL", "ResourceRecords"} or s["Type"] != kind or s["TTL"] != ORIGIN_TTL:
        return None
    if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
        return None
    value = records[0].get("Value")
    return value if isinstance(value, str) and set(records[0]) == {"Value"} else None


def _addresses(here):
    """What the name's A record sets hold, as they were read, whether or not they fit the routing record: each set's
    values and TTL, and what else it carries (an alias, a weight), so the record shows what caused a refusal."""
    out = []
    for s in here:
        if s["Type"] == "A":
            records = s.get("ResourceRecords")
            values = [r.get("Value") for r in records if isinstance(r, dict)] if isinstance(records, list) else []
            out.append({"values": [v for v in values if isinstance(v, str)], "ttl": s.get("TTL") if _whole(s.get("TTL")) else None,
                        "also": sorted(set(s) - {"Name", "Type", "TTL", "ResourceRecords"})})
    return out


def _answer_within(seconds, call):
    """call()'s answer, waited for at most `seconds` on this thread's own clock. A call that has not returned by then
    is left behind in its daemon thread, its answer never used, and Unknown is raised: the caller gets control back
    whatever the call is waiting for. An exception of the call is raised here as it was."""
    box = {}

    def work():
        try:
            box["answer"] = call()
        except BaseException as exc:  # noqa: BLE001 - handed to the waiting thread, which raises it
            box["failure"] = exc
    thread = threading.Thread(target=work, name="origin-read", daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive() or not box:
        raise Unknown(f"the origin name's read did not answer within {seconds:g} s")
    if "failure" in box:
        raise box["failure"]
    return box["answer"]


def read_origin(r53, cfg, deadline):
    """The origin name's record sets, from one answer of Route 53's listing (one answer is one view; pages could mix
    two). {"error"} when it could not be read whole or in time; else {"read": "absent"} or {"read": "present",
    "types", "a" (every A set's values and TTL as read), "consistent", "why", and, when the routing record has the
    plan's form, "revision", "owner", "mode", "target"}. A read that could not begin with its whole allowance before
    the deadline, that did not answer within that allowance, or that answered after the deadline, is unknown.
    Consistent means: one plain TXT set in the plan's form, an A set exactly when the target is an address and then
    with that address, and nothing else at the name. The listing shows pending changes too and is no proof of what
    the name servers give, let alone of public routing."""
    name = cfg["origin_name"]
    if deadline - time.monotonic() < ORIGIN_CONNECT_SECONDS + ORIGIN_READ_SECONDS:
        return {"error": "Unknown: no time left in this run for the origin name's read"}
    try:
        answer = _answer_within(ORIGIN_CONNECT_SECONDS + ORIGIN_READ_SECONDS, lambda: r53.list_resource_record_sets(
            HostedZoneId=cfg["origin_zone"], StartRecordName=name, MaxItems=str(ORIGIN_PAGE)))
        page, truncated = answer.get("ResourceRecordSets"), answer.get("IsTruncated")
        if not isinstance(page, list) or not isinstance(truncated, bool) or \
                not all(isinstance(s, dict) and isinstance(s.get("Name"), str) and isinstance(s.get("Type"), str) for s in page):
            raise Unknown("the listing did not read as record sets with a statement of its wholeness")
        here = [s for s in page if s["Name"] == name]
        if here != page[:len(here)]:
            raise Unknown("the listing gave the name's record sets out of order")
        if len(here) == len(page) and truncated:
            raise Unknown(f"the name holds more record sets than one answer gives ({len(here)}+)")
    except Unknown as exc:
        return {"error": f"Unknown: {exc}"}
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__}
    if time.monotonic() > deadline:
        return {"error": "Unknown: the origin name's read answered after the run's deadline"}
    if not here:
        return {"read": "absent"}
    seen = {"read": "present", "types": sorted(s["Type"] for s in here), "a": _addresses(here), "consistent": False}
    texts = [s for s in here if s["Type"] == "TXT"]
    value = _plain_set(texts[0], "TXT") if len(texts) == 1 else None
    form = ORIGIN_FORM.fullmatch(value) if value else None
    if not form:
        return {**seen, "why": "no single plain TXT record in the routing record's form"}
    rev, owner, parked, where, live, address = form.groups()
    seen.update(revision=int(rev), owner=owner, mode=parked or live, target=where or address)
    others = [s for s in here if s["Type"] != "TXT"]
    if seen["target"] == "none":
        if others:
            return {**seen, "why": f"the record names no address and the name holds {', '.join(s['Type'] for s in others)}"}
    elif len(others) != 1 or _plain_set(others[0], "A") != seen["target"]:
        return {**seen, "why": "the record names an address and the name does not hold exactly that plain A record"}
    return {**seen, "consistent": True, "why": None}


def credential(ssm, cfg):
    """The controller's credential, without SSM's trailing newline, or None."""
    try:
        value = ssm.get_parameter(Name=cfg["credential_param"], WithDecryption=True)["Parameter"]["Value"]
    except Exception:  # noqa: BLE001 - absent, denied or unreachable: the app cannot be asked
        return None
    value = value.strip()
    return value if _HEX.fullmatch(value) else None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is no answer: the credential is never sent on to another address."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def ask(http, url, token, timeout):
    """(status, answer): the app's JSON answer, or (status or None, None) when there is none."""
    request = urllib.request.Request(url, method="GET", headers={
        CONTROL_HEADER: token, "User-Agent": USER_AGENT, "Cache-Control": "no-cache"})
    try:
        with http(request, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return exc.code, None
    except Exception:  # noqa: BLE001 - a timeout, a refused connection, a page that is not JSON
        return None, None


def read_app(ssm, http, cfg, tasks, deadline):
    """The app's answers, asked only of a running task: quiescence and readiness."""
    if not any(t["status"] == "RUNNING" for t in tasks):
        return {"asked": False}
    token = credential(ssm, cfg)
    if token is None:
        return {"asked": False, "error": "no valid controller credential in SSM"}
    answers = {"asked": True}
    for name in ("quiescence", "ready"):
        timeout = min(HTTP_TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            answers[name] = {"status": None, "error": "no time left in this run"}
            continue
        status, answer = ask(http, f"{cfg['app_url']}/_control/{name}", token, timeout)
        answers[name] = {"status": status, "answer": answer if isinstance(answer, dict) else None}
    return answers


def observe(clients, cfg, deadline, http):
    service, tasks = read_ecs(clients["ecs"], cfg)
    return {"item": read_item(clients["dynamodb"], cfg), "intents": read_intents(clients["dynamodb"], cfg),
            "service": service, "tasks": tasks, "app": read_app(clients["ssm"], http, cfg, tasks, deadline),
            "origin": read_origin(clients["route53"], cfg, deadline)}


# --- what it would do ----------------------------------------------------------------------------------

def _quiescence(app):
    q = (app.get("quiescence") or {})
    a = q.get("answer")
    if q.get("status") == 200 and isinstance(a, dict) and isinstance(a.get("quiescent"), bool):
        return a
    return None


def work_counts(work):
    """The work counts that are not empty, {} for a positive no-work answer, or None when the three counts are missing,
    extra or malformed. The one judgement of no work shared by the reconciler, make sleep and the deploy guard
    (operator plan, section 4)."""
    if not isinstance(work, dict) or set(work) != set(WORK_KEYS) or not all(
            type(work[k]) is kind and (kind is not int or work[k] >= 0) for k, kind in WORK_KEYS.items()):
        return None
    return {k: v for k, v in work.items() if v}


def _ready(app):
    """True, False, or None for no usable answer. Not ready is 503 {"ready": false} today and 200 {"ready":
    false} once the app answers no 502, 503 or 504 itself (phase-2 plan revision 4, P4)."""
    r = app.get("ready") or {}
    a = r.get("answer") or {}
    if r.get("status") == 200 and a.get("ready") is True:
        return True
    if r.get("status") in (200, 503) and a.get("ready") is False:
        return False
    return None


def unambiguous(obs):
    """Exactly one task, running, of one deployment, with nothing pending and no more than one task wanted, and
    that task of the revision the service selects: only then can the app's public answers be attributed to it.
    """
    tasks, service = obs["tasks"], obs["service"]
    return (len(tasks) == 1 and tasks[0]["status"] == "RUNNING" and service.get("deployments") == 1
            and service.get("pending") == 0 and service.get("desired") in (0, 1)
            and tasks[0]["revision"] == service.get("task_definition"))


def _overlap(obs):
    """Why the observation is not attributable, in numbers, for the record."""
    tasks, service = obs["tasks"], obs["service"]
    if len(tasks) == 1 and tasks[0]["revision"] == service.get("task_definition"):
        revision = "of the service's revision"
    else:
        revision = "not one task of the service's revision"
    return (f"{len(tasks)} tasks, {service.get('deployments')} deployments, {service.get('pending')} pending, "
            f"desired {service.get('desired')}, {revision}")


def awake_proof(obs):
    """Clause 12's facts for the running task. Before the cutover (step 6) no origin name exists, so its routing,
    and with it a proven awake, cannot be established yet (the origin name will hold the task's public address); the public readiness is recorded on its own, and only when it is attributable."""
    if not unambiguous(obs):
        return {"identity": None, "routing": None, "public_ready": None, "proven": False,
                "why": f"not one running task of the service's revision with nothing pending ({_overlap(obs)}), "
                       "so nothing is attributable"}
    return {"identity": obs["tasks"][0]["revision"] == obs["service"]["task_definition"], "routing": None,
            "public_ready": _ready(obs["app"]), "proven": False,
            "why": f"{origin_said(obs['origin'])}; CloudFront does not use it before the cutover (step 6), so the routing "
                   "cannot be proven yet"}


def origin_said(origin):
    """What the reading of the origin name showed, in words, for the record."""
    if origin.get("error"):
        return f"the origin name could not be read ({origin['error']})"
    if origin["read"] == "absent":
        return "nothing is at the origin name"
    if not origin["consistent"]:
        return f"the origin name contradicts itself ({origin['why']})"
    return f"the origin name reads {origin['mode']} at routing revision {origin['revision']}, target {origin['target']}"


def origin_unknown(origin):
    """Why the origin name's reading lets the run decide nothing, or None when it read whole and consistent
    (design section 6: a failed, partial or self-contradicting read decides nothing and proves nothing)."""
    if origin.get("error") or origin["read"] == "absent" or not origin["consistent"]:
        return origin_said(origin)
    return None


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def incident(obs, previous, now):
    """The control path's silence: (unknown_since, alerted, email_now). An incident exists only while a task
    runs and its quiescence has no answer; the administrator is emailed once, 30 minutes in, and again only after the app
    has answered in between. A run that could not read ECS or the item carries the incident on unchanged."""
    carried = (previous.get("unknown_since") if _number(previous.get("unknown_since")) else None,
               previous.get("alerted") is True, False)
    if obs["item"].get("error") or obs["service"].get("error"):
        return carried
    q = _quiescence(obs["app"])   # an answer without its three counts is no answer here either
    if not any(t["status"] == "RUNNING" for t in obs["tasks"]) or (q is not None and work_counts(q.get("work")) is not None):
        return None, False, False
    since = carried[0] if carried[0] is not None else now
    email = now - since >= UNKNOWN_ALERT_SECONDS and not carried[1]
    return since, carried[1] or email, email


def _when(t):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime(t))
    except (OverflowError, OSError, ValueError):
        return f"{t:.0f}"


def _named(work):
    return ", ".join(f"{k} {json.dumps(v)}" for k, v in sorted(work.items()))


def _timed(op, now):
    """(outcome, why) when time alone resolves the intent, else None: further ahead than this clock allows is refused,
    and a sleep past its validity expires (operator plan, section 3), in any state."""
    ahead = op["at"] - now
    if ahead > AHEAD_SECONDS:
        return "refused", f"its time is {ahead:.0f} s ahead of the reconciler's clock (at most {AHEAD_SECONDS} s)"
    valid = SLEEP_VALID_SECONDS[op.get("force") is True]
    if op["kind"] == "sleep" and now - op["at"] > valid:
        return "expired", f"not carried out within {valid // 60} minutes of its time"
    return None


REPAIR = ("desired count 0 while the task holds work or protection, or a wake or hold is pending; the repair rule "
          "restores 1")


def _decision(obs, now, op, held):
    """The decision for what the dry run observes, with the pending operator intent's "outcome" and "because" (None
    without one). The rows are those of the operator plan's section 5 that a dry run can see (section 10): asleep,
    waking, going_to_sleep, replacing and awake."""
    service, app = obs["service"], obs["app"]
    kind = op["kind"] if op else None
    wakes, force = kind in ("wake", "hold"), bool(op and op.get("force") is True)
    name = f"an operator {'forced ' if force else ''}{kind} (intent {op['seq']})" if op else ""

    def out(would, why, outcome=None, because=None):
        return {"would": would, "why": why, "outcome": outcome if op else None, "because": because if op else None}

    if service.get("error"):
        return out("nothing", f"ECS could not be read ({service['error']})", "waits", "ECS could not be read")
    running = [t for t in obs["tasks"] if t["status"] == "RUNNING"]
    if not running:
        if service["desired"] == 0 and not obs["tasks"] and service["pending"] == 0:              # asleep
            if wakes:
                ended = kind == "hold" and op["until"] <= now
                return out("wake", f"asleep, with {name}", "started", "asleep: it would wake the app" +
                           ("; its hold has already ended" if ended else "; the hold applies once awake"
                            if kind == "hold" else ""))
            if held:
                return out("wake", "asleep, with a hold in force", "done", "already asleep")
            return out("nothing", "asleep: no task, nothing pending, desired count 0", "done", "already asleep")
        why = (f"a task is starting or stopping (desired count {service['desired']}, {service['pending']} pending, "
               f"{len(obs['tasks'])} tasks not yet running)")
        if service["desired"] >= 1:                                                               # waking
            return out("nothing", why, *(("done", "the app is waking") if wakes else ("waits", "it waits for the wake's end")))
        return out("nothing", why, *(("waits", "the wake follows the sleep") if wakes else ("done", "a task is already stopping")))
    if not unambiguous(obs):   # replacing; before any decision that rests on a task or the app's answers
        why = (f"a deployment or an overlap is in progress, or ECS's answers disagree ({_overlap(obs)}), so nothing "
               "is attributable")
        if wakes and service["desired"] == 0:   # every task is being stopped: nothing will serve
            return out("nothing", why, "waits", "the wake follows the sleep")
        return out("nothing", why, *(("done", "a task serves during the deployment or overlap") if wakes
                                     else ("waits", "it waits for the deployment's or the overlap's end")))
    q = _quiescence(app)
    counts = work_counts(q.get("work")) if q else None
    detail = app.get("error") or f"quiescence answered {(app.get('quiescence') or {}).get('status')}"
    silent = f"the app's control path does not answer ({detail})"
    if q is not None and counts is None:   # an answer without its three counts is not a positive no-work answer
        q, silent = None, "the app's work counts are missing or malformed"
    work = counts or {}
    protected = running[0]["protected"]
    if service["desired"] == 0:                       # the one task is being stopped: going_to_sleep as seen here
        if kind == "sleep" and force:
            return out("sleep", f"{name}: drain, end-work, quiescence, then the stop under way", "started",
                       "it would end any work and finish the sleep")
        if kind == "sleep":
            if work or protected:
                return out("repair_desired_count", REPAIR, "refused",
                           f"work in progress: {_named(work)}" if work else "the task holds its protection")
            if q is None:
                return out("nothing", "ECS is stopping the task (desired count 0)", "refused",
                           f"{silent}, so work may be in progress")
            return out("nothing", "ECS is stopping the task (desired count 0)", "done", "a stop is already under way")
        if wakes or work or held or protected:
            return out("repair_desired_count", REPAIR, "started", "the repair rule would restore the desired count")
        return out("nothing", "ECS is stopping the task (desired count 0)")
    if kind == "sleep" and force:                                                                  # awake
        tail = f", ending {_named(work)}" if work else (", its work unknown" if q is None else "")
        return out("sleep", f"{name}: drain, end-work, quiescence, then sleep{tail}", "started",
                   "it would end any work and put the app to sleep")
    result = (None, None)
    if kind == "sleep":
        if q is None:
            result = ("refused", f"{silent}, so work may be in progress")
        elif work:
            result = ("refused", f"work in progress: {_named(work)}; make sleep ARGS=--force ends it")
        else:
            return out("sleep", f"{name}, and the app answered no work", "started", "it would put the app to sleep")
    elif kind == "wake":
        result = ("done", "awake")
    elif kind == "hold":
        result = ("done", f"awake; the hold is in force until {_when(op['until'])}" if op["until"] > now
                  else f"awake; the hold ended at {_when(op['until'])}")
    if q is None:   # the intent resolved, the idle decision as before
        return out("nothing", f"{silent}; unknown is not idle, so nothing stops", *result)
    if held:
        return out("nothing", "a hold is in force; idle sleep waits for its end", *result)
    if q["quiescent"]:
        return out("sleep", f"the app answered quiescent: no work, {q.get('idle_seconds')} s without use, no hold",
                   *result)
    return out("nothing", f"in use: {q.get('idle_seconds')} s without use of {IDLE_SECONDS}; work {q.get('work')}",
               *result)


def decide(obs, now, marks=None):
    """{"would", "why"}: the one step towards the intended state it would take now, and why; with "intent" when an
    operator intent is pending: its outcome (done, refused, expired, started or waits) and why (the operator plan,
    sections 2, 5 and 10). A failed read of the item or of the intents decides and resolves nothing."""
    item, intents = obs["item"], obs["intents"]
    if item.get("error"):
        return {"would": "nothing", "why": f"the lifecycle item could not be read ({item['error']})"}
    if intents.get("error"):
        return {"would": "nothing", "why": f"the operators' intents could not be read ({intents['error']})"}
    if origin_unknown(obs["origin"]):
        return {"would": "nothing", "why": f"{origin_unknown(obs['origin'])}, so nothing is decided"}
    handled = (marks or {}).get("op_handled", 0)
    if intents["seq"] < handled:
        return {"would": "nothing", "why": f"the operators' sequence {intents['seq']} is below this record's mark "
                                           f"{handled}: their item was made again, so it is not trusted"}
    op = intents["op"] if intents["op"] and intents["op"]["seq"] > handled else None
    held = intents["hold_until"] is not None and intents["hold_until"] > now
    timed = _timed(op, now) if op else None
    decision = _decision(obs, now, None if timed else op, held)
    outcome, because = timed or (decision["outcome"], decision["because"])
    decision = {"would": decision["would"], "why": decision["why"]}
    if op:
        first, last = handled + 1, op["seq"] - 1
        decision["intent"] = {
            "seq": op["seq"], "kind": op["kind"], "force": op.get("force"), "until": op.get("until"),
            "outcome": outcome, "why": because,
            "superseded": None if last < first else (f"{first}" if first == last else f"{first} to {last}")}
    return decision


# --- one run ---------------------------------------------------------------------------------------------

def summary(obs):
    """What the record keeps of an observation: no credential, no answer content beyond the counts and the app's
    own view of its task protection (REQ-594 step 3c), kept next to ECS's reading of it."""
    item, app = obs["item"], obs["app"]
    q = _quiescence(app)
    protection = q.get("protection") if q and isinstance(q.get("protection"), dict) else None
    return {
        "item": item.get("error") or ("present" if item.get("present") else "absent"),
        "state": item.get("state"), "service": obs["service"], "origin": obs["origin"],
        "tasks": [{k: t[k] for k in ("arn", "revision", "status", "health", "address", "protected")}
                  for t in obs["tasks"]],
        "app": {"asked": app.get("asked"), "error": app.get("error"),
                "quiescence_status": (app.get("quiescence") or {}).get("status"),
                "quiescent": q.get("quiescent") if q else None, "idle_seconds": q.get("idle_seconds") if q else None,
                "work": q.get("work") if q else None, "ready": _ready(app), "protection": protection}}


def carried(previous):
    """The dry run's own mark and resolutions, from its last record (operator plan, section 10)."""
    marks = previous.get("marks") if isinstance(previous.get("marks"), dict) else {}
    handled = marks.get("op_handled")
    resolved = [r for r in previous.get("resolved") or [] if isinstance(r, dict)] \
        if isinstance(previous.get("resolved"), list) else []
    return {"op_handled": handled if _whole(handled) and handled >= 0 else 0}, resolved[-RESOLVED_KEPT:]


def intents_seen(intents):
    """What the record keeps of the operators' item: no caller ARN and no command id."""
    if intents.get("error"):
        return {"read": intents["error"]}
    op = intents["op"]
    return {"read": "present" if intents["seq"] else "absent", "seq": intents["seq"],
            "hold_until": intents["hold_until"],
            "op": {k: op.get(k) for k in ("kind", "seq", "at", "force", "until")} if op else None}


def run(clients, cfg, now=None, budget=20.0, http=None):
    """Observe, decide and record the dry run's own attribute; returns the record."""
    now = time.time() if now is None else now
    obs = observe(clients, cfg, time.monotonic() + budget, http or OPENER.open)
    item = obs["item"]
    previous = item.get("dry_run") if item.get("present") and isinstance(item.get("dry_run"), dict) else {}
    marks, resolved = carried(previous)
    since, alerted, email = incident(obs, previous, now)
    decision = decide(obs, now, marks)
    intent, pending = decision.pop("intent", None), None
    if intent and intent["outcome"] in ("done", "refused", "expired"):   # resolved: the mark moves, an entry is kept
        marks = {"op_handled": intent["seq"]}
        resolved = (resolved + [dict(intent, at=now)])[-RESOLVED_KEPT:]
    elif intent:                                                          # started or waits: still pending
        pending = intent
    read_version = item.get("dry_run_version") if _whole(item.get("dry_run_version")) else None
    record = {"at": now, "mode": "dry run", **decision, "email_igor": email, "unknown_since": since,
              "alerted": alerted, "awake": None if obs["service"].get("error") else awake_proof(obs),
              "intents": intents_seen(obs["intents"]), "marks": marks, "pending": pending, "resolved": resolved,
              "observed": summary(obs)}
    if item.get("error"):   # an unread item keeps its stored record, and with it the incident's clock
        return {**record, "stored": False}
    return {**record, "stored": store(clients["dynamodb"], cfg, record, read_version)}


def store(ddb, cfg, record, read_version):
    """The record written only over the version this run read, which the item keeps beside it as dry_run_version:
    when another run stored a record first, its mark and resolutions stand, this run
    stores nothing and says so, and the next run decides again from the newer record. The mark never falls and a
    stored resolution never disappears."""
    values = {":d": typed(record), ":next": typed((read_version or 0) + 1)}
    if read_version is None:
        condition = "attribute_not_exists(#v)"
    else:
        condition, values[":read"] = "#v = :read", typed(read_version)
    try:
        ddb.update_item(TableName=cfg["table"], Key=KEY, UpdateExpression="SET #d = :d, #v = :next",
                        ConditionExpression=condition, ExpressionAttributeNames={"#d": "dry_run", "#v": "dry_run_version"},
                        ExpressionAttributeValues=values)
    except Exception as exc:  # noqa: BLE001 - only the failed condition is a concurrent run; anything else is raised
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code") or type(exc).__name__
        if code != "ConditionalCheckFailedException":
            raise
        return False
    return True


def handler(event, context):
    """The Lambda entry: one dry run within the invocation's remaining time, one log line."""
    import boto3                       # provided by the Lambda runtime
    from botocore.config import Config
    bounded = Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 2})
    clients = {name: boto3.client(name, config=bounded) for name in ("dynamodb", "ecs", "ssm")}
    clients["route53"] = boto3.client("route53", config=Config(   # one attempt, within read_origin's allowance
        connect_timeout=ORIGIN_CONNECT_SECONDS, read_timeout=ORIGIN_READ_SECONDS, retries={"total_max_attempts": 1}))
    budget = max(1.0, context.get_remaining_time_in_millis() / 1000.0 - 5.0) if context else 20.0
    record = run(clients, config(), budget=budget)
    print(json.dumps({"lifecycle": record["mode"], "would": record["would"], "why": record["why"],
                      "email_igor": record["email_igor"], "stored": record["stored"]}))
    return {"would": record["would"]}
