"""REQ-594 phase 2, step 3b: TestRobin's lifecycle reconciler, in dry run.

Design: the step 3 design, revision 5 (sections 2, 3 and 6). The app's
lifecycle lives in one DynamoDB item (key pk "app"). Each run observes the item, the ECS service and its
tasks, the origin name in Route 53 and the app's own answers, and decides the one step it would take
towards the intended state.

This module is the dry run, which is all that step 3 builds: it observes and decides and changes nothing.
It writes only the item's `dry_run` attribute: what it observed, what it would do and why, and when. It
never takes the lease, never writes `state`, `transition` or `history`, never calls the app's admission,
drain, handover or end-work, and never changes the desired count or DNS. Its reads are the item, ECS, DNS
and the app's two read-only control paths. Readiness is asked only of a task that is already running, so
the dry run never starts anything and never wakes the database.

Silence is never idleness: when the app's control path does not answer, the decision is to do nothing, and
after 30 minutes without an answer the record says that the administrator would be emailed, once per incident.

Until the probe inside the VPC exists (it needs the TLS listener, which waits for step 2's certificate),
the app's answers are read through app.testrobin.ai with the controller's credential: CloudFront adds the
origin header, and these paths are never cached and never count as use. With two tasks running (a deploy's
overlap) that answer may come from either, so the dry run decides nothing then.

It runs in AWS Lambda (Python 3.13) every minute; the runtime provides boto3, which only handler() imports.
run() takes its clients as arguments, so the tests drive it with stand-ins.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

IDLE_SECONDS = 2 * 60 * 60        # REQ-594 clause 5: two hours without use
UNKNOWN_ALERT_SECONDS = 30 * 60   # design section 3: a silent control path emails the administrator once after 30 minutes
HTTP_TIMEOUT = 5.0                # seconds for one of the app's answers, at most
USER_AGENT = "TestRobin-lifecycle/1 (REQ-594)"   # the firewall refuses a request without a User-Agent
CONTROL_HEADER = "X-TestRobin-Control"
KEY = {"pk": {"S": "app"}}
SETTINGS = {  # the Lambda's environment, set by the setup script; a missing one stops the run (no silent default)
    "table": "LIFECYCLE_TABLE", "cluster": "ECS_CLUSTER", "service": "ECS_SERVICE", "app_url": "APP_URL",
    "credential_param": "CONTROL_CREDENTIAL_PARAM"}
_HEX = re.compile(r"[0-9a-f]{32,}")


def config(env=None):
    """The run's settings from the environment. ORIGIN_ZONE_ID and ORIGIN_NAME come together or not at all:
    the origin name does not exist before step 2's certificate part."""
    env = os.environ if env is None else env
    missing = [name for name in SETTINGS.values() if not env.get(name)]
    if missing:
        raise RuntimeError(f"lifecycle reconciler: {', '.join(missing)} not set (REQ-594)")
    cfg = {key: env[name] for key, name in SETTINGS.items()}
    if not cfg["app_url"].startswith("https://"):
        raise RuntimeError("lifecycle reconciler: APP_URL must be an https address (REQ-594 clause 6)")
    cfg["app_url"] = cfg["app_url"].rstrip("/")
    zone, name = env.get("ORIGIN_ZONE_ID") or None, env.get("ORIGIN_NAME") or None
    if bool(zone) != bool(name):
        raise RuntimeError("lifecycle reconciler: ORIGIN_ZONE_ID and ORIGIN_NAME go together (REQ-594)")
    cfg["zone"], cfg["origin_name"] = zone, name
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
    try:
        resp = ddb.get_item(TableName=cfg["table"], Key=KEY, ConsistentRead=True)
    except Exception as exc:  # noqa: BLE001 - any failure to read is reported by its type
        return {"error": type(exc).__name__}
    item = resp.get("Item")
    if not item:
        return {"present": False}
    return {"present": True, **{k: plain(v) for k, v in item.items() if k != "pk"}}


def _address(task):
    for attachment in task.get("attachments") or []:
        if attachment.get("type") == "ElasticNetworkInterface":
            for detail in attachment.get("details") or []:
                if detail.get("name") == "privateIPv4Address":
                    return detail.get("value")
    return None


def read_ecs(ecs, cfg):
    """(service, tasks): the service's counts and task definition, and its tasks that ECS wants running."""
    try:
        found = ecs.describe_services(cluster=cfg["cluster"], services=[cfg["service"]]).get("services") or []
        active = [s for s in found if s.get("status") == "ACTIVE"]
        if not active:
            return {"error": "ServiceMissing"}, []
        s = active[0]
        service = {"desired": s["desiredCount"], "running": s["runningCount"], "pending": s["pendingCount"],
                   "task_definition": s["taskDefinition"], "deployments": len(s.get("deployments") or [])}
        arns = ecs.list_tasks(cluster=cfg["cluster"], serviceName=cfg["service"],
                              desiredStatus="RUNNING").get("taskArns") or []
        tasks = []
        if arns:
            described = ecs.describe_tasks(cluster=cfg["cluster"], tasks=arns).get("tasks") or []
            protected = {p["taskArn"]: p for p in
                         ecs.get_task_protection(cluster=cfg["cluster"], tasks=arns).get("protectedTasks") or []}
            for t in described:
                p = protected.get(t["taskArn"]) or {}
                until = p.get("expirationDate")
                tasks.append({"arn": t["taskArn"], "revision": t.get("taskDefinitionArn"),
                              "status": t.get("lastStatus"), "health": t.get("healthStatus"),
                              "address": _address(t), "protected": bool(p.get("protectionEnabled")),
                              "protected_until": until.timestamp() if hasattr(until, "timestamp") else until})
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__}, []
    return service, tasks


def _record_set(r53, zone, name, kind):
    resp = r53.list_resource_record_sets(HostedZoneId=zone, StartRecordName=name, StartRecordType=kind,
                                         MaxItems="1")
    for rs in resp.get("ResourceRecordSets") or []:
        if rs.get("Name", "").rstrip(".") == name.rstrip(".") and rs.get("Type") == kind:
            return {"values": [r["Value"] for r in rs.get("ResourceRecords") or []], "ttl": rs.get("TTL")}
    return None


def read_dns(r53, cfg):
    if not cfg["origin_name"]:
        return {"configured": False}
    try:
        return {"configured": True, "a": _record_set(r53, cfg["zone"], cfg["origin_name"], "A"),
                "txt": _record_set(r53, cfg["zone"], cfg["origin_name"], "TXT")}
    except Exception as exc:  # noqa: BLE001
        return {"configured": True, "error": type(exc).__name__}


def credential(ssm, cfg):
    """The controller's credential, without SSM's trailing newline, or None."""
    try:
        value = ssm.get_parameter(Name=cfg["credential_param"], WithDecryption=True)["Parameter"]["Value"]
    except Exception:  # noqa: BLE001 - absent, denied or unreachable: the app cannot be asked
        return None
    value = value.strip()
    return value if _HEX.fullmatch(value) else None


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
    return {"item": read_item(clients["dynamodb"], cfg), "service": service, "tasks": tasks,
            "dns": read_dns(clients["route53"], cfg),
            "app": read_app(clients["ssm"], http, cfg, tasks, deadline)}


# --- what it would do ----------------------------------------------------------------------------------

def _quiescence(app):
    q = (app.get("quiescence") or {})
    a = q.get("answer")
    if q.get("status") == 200 and isinstance(a, dict) and isinstance(a.get("quiescent"), bool):
        return a
    return None


def _ready(app):
    r = app.get("ready") or {}
    a = r.get("answer") or {}
    if r.get("status") == 200 and a.get("ready") is True:
        return True
    if r.get("status") == 503 and a.get("ready") is False:
        return False
    return None


def awake_proof(obs):
    """Clause 12's three facts for the running task: its identity, its routing and the public known record."""
    service, tasks = obs["service"], [t for t in obs["tasks"] if t["status"] == "RUNNING"]
    current = [t for t in tasks if t["revision"] == service.get("task_definition")]
    dns = obs["dns"]
    if not dns.get("configured"):
        routing = None  # no origin name yet: the load balancer routes until the cutover (step 6)
    elif dns.get("error") or not dns.get("a"):
        routing = False
    else:
        routing = bool(current) and dns["a"]["values"] == [current[0]["address"]]
    ready = _ready(obs["app"])
    return {"identity": bool(current), "routing": routing, "ready": ready,
            "proven": bool(current) and routing is True and ready is True}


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
    if not any(t["status"] == "RUNNING" for t in obs["tasks"]) or _quiescence(obs["app"]) is not None:
        return None, False, False
    since = carried[0] if carried[0] is not None else now
    email = now - since >= UNKNOWN_ALERT_SECONDS and not carried[1]
    return since, carried[1] or email, email


def decide(obs, now):
    """{"would", "why"}: the one step towards the intended state it would take now, and why."""
    item, service, app = obs["item"], obs["service"], obs["app"]
    if item.get("error"):
        return {"would": "nothing", "why": f"the lifecycle item could not be read ({item['error']})"}
    if service.get("error"):
        return {"would": "nothing", "why": f"ECS could not be read ({service['error']})"}
    held = _number(item.get("hold_until")) and item["hold_until"] > now
    wake_pending = item.get("wake_pending") is True
    running = [t for t in obs["tasks"] if t["status"] == "RUNNING"]
    if not running:
        if service["desired"] == 0:
            if wake_pending or held:
                return {"would": "wake",
                        "why": "asleep, with a pending wake" if wake_pending else "asleep, with a hold in force"}
            return {"would": "nothing", "why": "asleep: no task, desired count 0"}
        return {"would": "nothing", "why": f"a task is starting (desired count {service['desired']})"}
    q = _quiescence(app)
    work = bool(q and any(bool(v) for v in (q.get("work") or {}).values()))
    if service["desired"] == 0:
        if work or wake_pending or held or any(t["protected"] for t in running):
            return {"would": "repair_desired_count",
                    "why": "desired count 0 while the task holds work or protection, or a wake or hold is "
                           "pending; the repair rule restores 1"}
        return {"would": "nothing", "why": "ECS is stopping the task (desired count 0)"}
    if len(running) > 1 or service["deployments"] > 1:
        return {"would": "nothing", "why": f"a deployment is in progress ({len(running)} tasks running, "
                                           f"{service['deployments']} deployments); the app's answers may come from either"}
    if q is None:
        detail = app.get("error") or f"quiescence answered {(app.get('quiescence') or {}).get('status')}"
        return {"would": "nothing",
                "why": f"the app's control path does not answer ({detail}); unknown is not idle, so nothing stops"}
    if held:
        return {"would": "nothing", "why": "a hold is in force; idle sleep waits for its end"}
    if q["quiescent"]:
        return {"would": "sleep",
                "why": f"the app answered quiescent: no work, {q.get('idle_seconds')} s without use, no hold"}
    return {"would": "nothing",
            "why": f"in use: {q.get('idle_seconds')} s without use of {IDLE_SECONDS}; work {q.get('work')}"}


# --- one run ---------------------------------------------------------------------------------------------

def summary(obs):
    """What the record keeps of an observation: no credential, no answer content beyond the counts."""
    item, app = obs["item"], obs["app"]
    q = _quiescence(app)
    return {
        "item": item.get("error") or ("present" if item.get("present") else "absent"),
        "state": item.get("state"), "service": obs["service"],
        "tasks": [{k: t[k] for k in ("arn", "revision", "status", "health", "address", "protected")}
                  for t in obs["tasks"]],
        "dns": obs["dns"],
        "app": {"asked": app.get("asked"), "error": app.get("error"),
                "quiescence_status": (app.get("quiescence") or {}).get("status"),
                "quiescent": q.get("quiescent") if q else None, "idle_seconds": q.get("idle_seconds") if q else None,
                "work": q.get("work") if q else None, "ready": _ready(app)}}


def run(clients, cfg, now=None, budget=20.0, http=None):
    """Observe, decide and record the dry run's own attribute; returns the record."""
    now = time.time() if now is None else now
    obs = observe(clients, cfg, time.monotonic() + budget, http or urllib.request.urlopen)
    item = obs["item"]
    previous = item.get("dry_run") if item.get("present") and isinstance(item.get("dry_run"), dict) else {}
    since, alerted, email = incident(obs, previous, now)
    record = {"at": now, "mode": "dry run", **decide(obs, now), "email_igor": email, "unknown_since": since,
              "alerted": alerted, "awake": None if obs["service"].get("error") else awake_proof(obs),
              "observed": summary(obs)}
    clients["dynamodb"].update_item(TableName=cfg["table"], Key=KEY, UpdateExpression="SET dry_run = :d",
                                    ExpressionAttributeValues={":d": typed(record)})
    return record


def handler(event, context):
    """The Lambda entry: one dry run within the invocation's remaining time, one log line."""
    import boto3                       # provided by the Lambda runtime
    from botocore.config import Config
    bounded = Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 2})
    clients = {name: boto3.client(name, config=bounded) for name in ("dynamodb", "ecs", "route53", "ssm")}
    budget = max(1.0, context.get_remaining_time_in_millis() / 1000.0 - 5.0) if context else 20.0
    record = run(clients, config(), budget=budget)
    print(json.dumps({"lifecycle": record["mode"], "would": record["would"], "why": record["why"],
                      "email_igor": record["email_igor"]}))
    return {"would": record["would"]}
