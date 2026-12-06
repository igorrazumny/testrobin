"""REQ-594 step 6 part 4 (b), b2.1b: the world of the owner's function, its two remaining proofs (TC-REQ-594-81).

1. The app over HTTPS (the contract's section 4 and trace 9) against a real TLS server on this machine, through the
   module's own opener: one request, the credential, no redirect followed, a body too long or of another kind, a body
   that stalls, a certificate that does not verify.
2. A whole sleep and a whole wake with the REAL owner, the REAL mover and the store, through this world, on a small
   stand-in for AWS and the app that keeps state the way the services do (Keep a
   real-owner check when the world is wired). Nothing here reaches a network beyond this machine's own loopback.
"""
import copy
import datetime
import importlib.util
import io
import json
import ssl
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

HERE = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(f"cycle_suite_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base, shelf = load("test_req594_owner_world"), load("test_req594_owner_store")
wmod, store, owner, mover = base.wmod, base.store, base.owner, base.mover
KEY, NOW, COMMAND = "f" * 64, base.NOW, {"admission": "closed", "task": base.TASK, "start": "s1", "seq": 7}
WORK = {"admission_held": False, "browser_reserved": False, "run_tasks": 0}


# --- 1. the app over HTTPS ------------------------------------------------------------------------------------------

class App(BaseHTTPRequestHandler):
    """Answers each path as the case planned it: (status, body, headers, seconds to wait before the body)."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def serve(self, body):
        self.server.seen.append((self.command, self.path, {key.lower(): value for key, value in self.headers.items()}, body))
        status, answer, headers, wait = self.server.plan.get(self.path, (404, b"{}", (), 0))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.flush()
        time.sleep(wait)
        self.wfile.write(answer)

    def do_GET(self):
        self.serve(None)

    def do_POST(self):
        self.serve(self.rfile.read(int(self.headers.get("Content-Length") or 0)))


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    """(the server, a context that trusts its certificate): a TLS server on this machine with a certificate of its own."""
    pair, folder = ec.generate_private_key(ec.SECP256R1()), tmp_path_factory.mktemp("tls")
    who, at = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]), datetime.datetime.now(datetime.timezone.utc)
    made = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(pair.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(at - datetime.timedelta(minutes=5)).not_valid_after(at + datetime.timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(pair, hashes.SHA256()))
    (folder / "certificate").write_bytes(made.public_bytes(serialization.Encoding.PEM))
    (folder / "pair").write_bytes(pair.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server = ThreadingHTTPServer(("127.0.0.1", 0), App)
    server.seen, server.plan, server.daemon_threads = [], {}, True
    served = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    served.load_cert_chain(folder / "certificate", folder / "pair")
    server.socket = served.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, ssl.create_default_context(cafile=str(folder / "certificate"))
    server.shutdown()


@pytest.fixture
def app(tls):
    """(the world asking that server, the server, the SSM stubber)."""
    server, trusting = tls
    server.seen[:], server.plan = [], {}
    stub = Stubber(base.REAL["ssm"])
    stub.activate()
    cfg = dict(wmod.config(base.ENVIRON), app_url=f"https://localhost:{server.server_address[1]}")
    world = wmod.World(base.REAL, cfg, owner, mover, store, remaining=lambda: 300.0, reserve=20.0, open_=wmod.opener(trusting).open, clock=lambda: NOW)
    yield world, server, stub
    stub.deactivate()
    stub.assert_no_pending_responses()


def credential(stub, value=KEY + "\n"):
    stub.add_response("get_parameter", {"Parameter": {"Name": "/testrobin/CONTROL", "Value": value}}, {"Name": "/testrobin/CONTROL", "WithDecryption": True})


def page(value, status=200, headers=(), wait=0):
    return status, value if isinstance(value, bytes) else json.dumps(value).encode(), headers, wait


def test_readiness_and_the_gate_are_each_one_request_with_the_credential(app):
    world, server, stub = app
    credential(stub)                                 # asked of SSM ONCE for both requests: once per invocation
    ready, closed = {"ready": True, "task": base.TASK, "start": "s1"}, dict(COMMAND, work=WORK, busy=False)
    server.plan = {"/_control/ready": page(ready), "/_control/admission": page(closed)}
    assert world.ready() == ("answered", 200, ready)
    got = world.gate(COMMAND)
    assert got == ("answered", 200, closed) and owner.gate_proof(got[2], COMMAND) is False
    (get, path, sent, _), (post, where, also, body) = server.seen
    assert (get, path, post, where) == ("GET", "/_control/ready", "POST", "/_control/admission") and json.loads(body) == COMMAND and len(body) <= 1024
    assert sent["x-testrobin-control"] == also["x-testrobin-control"] == KEY and sent["user-agent"] == wmod.USER_AGENT and also["content-type"] == "application/json"
    assert KEY not in repr(got) and world.outstanding() == 0
    assert world.gate(dict(COMMAND, start="s" * 2000)) == ("unanswered", "not sent: the command is longer than the app takes") and len(server.seen) == 2
    world.fresh()                                    # the next invocation reads it again
    credential(stub)
    assert world.ready()[0] == "answered" and len(server.seen) == 3


def test_a_redirect_is_not_followed_and_another_status_is_still_the_apps_answer(app):
    world, server, stub = app
    credential(stub)
    server.plan = {"/_control/ready": page({"moved": True}, 302, [("Location", "/elsewhere")]), "/elsewhere": page({"ready": True}),
                   "/_control/admission": page({"detail": "stale", **COMMAND}, 409)}
    assert world.ready() == ("answered", 302, {"moved": True}) and [seen[1] for seen in server.seen] == ["/_control/ready"]
    assert world.gate(COMMAND) == ("answered", 409, {"detail": "stale", **COMMAND})
    server.plan["/_control/ready"] = page({"ready": False}, 503)
    assert world.ready() == ("answered", 503, {"ready": False})


@pytest.mark.parametrize("what, body", [
    ("longer than the limit", b'{"ready": true, "pad": "' + b"x" * (64 * 1024) + b'"}'),
    ("one whole object that is one byte longer than the limit", b'{"ready": true, "pad": "' + b"x" * (64 * 1024 - 25) + b'"}'),
    ("an object within the limit and blanks beyond it", b'{"ready": true}' + b" " * (64 * 1024)),
    ("a list", b'[{"ready": true}]'),
    ("text", b"ready"),
    ("not UTF-8", b'{"ready": "\xff"}'),
    ("nothing", b""),
])
def test_a_body_that_is_too_long_or_no_json_object_is_no_body(app, what, body):
    world, server, stub = app
    credential(stub)
    server.plan = {"/_control/ready": page(body)}
    assert world.ready() == ("answered", 200, None)
    server.plan = {"/_control/ready": page(b'{"ready": true, "pad": "' + b"x" * (64 * 1024 - 26) + b'"}')}      # exactly the limit is still read
    assert world.ready()[2]["ready"] is True


def test_a_body_that_stalls_past_the_total_time_is_unanswered_and_a_gate_command_is_then_left_behind(app, monkeypatch):
    world, server, stub = app
    credential(stub)
    monkeypatch.setattr(wmod, "HTTP_SECONDS", 0.3)
    server.plan = {"/_control/ready": page({"ready": True}, wait=1.0), "/_control/admission": page(dict(COMMAND, work=WORK, busy=False), wait=1.0)}
    began = time.monotonic()
    assert world.ready() == ("unanswered", "no answer within 0.3 s") and time.monotonic() - began < 0.9 and world.outstanding() == 0
    assert world.gate(COMMAND) == ("unanswered", "no answer within 0.3 s") and world.outstanding() == 1      # it may still arrive
    assert world.gate(COMMAND) == ("unanswered", "not sent: an earlier change of this function has not returned")
    assert world.settle(5) == 0 and [seen[0] for seen in server.seen] == ["GET", "POST"]
    assert world.late() == []                        # a gate command's late answer is dropped: the same numbered command is repeated


def test_a_certificate_that_does_not_verify_gets_no_request(app):
    world, server, stub = app
    credential(stub)
    world.open = wmod.opener().open                  # the system's roots do not know this server's certificate
    assert world.ready() == ("unanswered", "SSLCertVerificationError") and world.gate(COMMAND) == ("unanswered", "SSLCertVerificationError")
    assert server.seen == []                         # the credential never left: no request was made


@pytest.mark.parametrize("value", ["", "not hex", "f" * 31, "F" * 64])
def test_without_a_credential_that_reads_as_one_nothing_is_sent(app, value):
    world, server, stub = app
    credential(stub, value)
    assert world.ready() == ("unanswered", "not sent: the controller's credential could not be read")
    stub.add_client_error("get_parameter", service_error_code="AccessDeniedException")        # asked again: a failed read is not kept
    assert world.gate(COMMAND) == ("unanswered", "not sent: the controller's credential could not be read") and server.seen == []
    for command in ({"admission": "closed"}, dict(COMMAND, extra=1), "close", dict(COMMAND, start="s" * 2000)):
        assert world.gate(command)[1].startswith("not sent: ")


# --- 2. a whole sleep and a whole wake ----------------------------------------------------------------------------

TASKS = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/{:032d}"
MOVER_ID, NAME, FIRST = shelf.MOVER_ID, base.NAME, "18.117.5.1"


class Answer:
    def __init__(self, status, body):
        self.status, self.body = status, json.dumps(body).encode()

    def read(self, limit):
        return self.body[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class Cloud:
    """AWS and the app as one sleep and one wake see them, behind the clients' own method names. tick() is time
    passing in ECS: a task that is being stopped reads STOPPED, a task that is starting runs."""

    def __init__(self):
        journal = dict(shelf.journal("live", FIRST), handover=dict(shelf.journal()["handover"], name=NAME, zone=base.ZONE))
        published = journal["published"]
        state = {"epoch": "e1", "phase": "awake", "task": TASKS.format(1), "start": "s1", "definition": base.DEFINITION, "address": FIRST, "held": None,
                 "gate": {"admission": "open", "seq": 1}, "seq_floor": 1, "wake": {"pending": 0, "served": 0}, "sleep_seen": 0, "back_seen": 0,
                 "open": None, "cycle": None, "deadline": None, "done": [],
                 # part 5 (4b, v .17): a sleep is taken only under route direct, so the cloud starts committed to it
                 "route": "direct", "route_gen": 0, "prepared": {"epoch": "e1", "gen": 0, "seq": 1, "task": TASKS.format(1), "start": "s1", "definition": base.DEFINITION,
                                                                  "address": FIRST, "name": {"revision": published["rev"], "claim": published["claim"], "id": published["id"]}}}
        self.table = shelf.Table(state, journal)
        self.table.item["deploy"] = {"S": json.dumps(base.RECORD)}
        self.intent, self.clock, self.made = {}, NOW, 1
        self.desired, self.wanted, self.status = 1, [TASKS.format(1)], {TASKS.format(1): "RUNNING"}
        self.cards, self.starts, self.gate = {TASKS.format(1): ("eni-0000000000000001", FIRST)}, {TASKS.format(1): "s1"}, {"admission": "open", "seq": 1}
        self.sets, self.counts, self.changes, self.commands, self.spoil = mover.pair(NAME, journal["published"]["txt"], FIRST), [], [], [], 0

    def clients(self):
        return {name: self for name in ("ecs", "ec2", "dynamodb", "ssm", "route53")}

    def tick(self):
        self.status = {arn: {"STOPPING": "STOPPED", "PENDING": "RUNNING"}.get(status, status) for arn, status in self.status.items()}

    def running(self):
        return [arn for arn in self.wanted if self.status[arn] == "RUNNING"]

    # ECS and EC2
    def describe_services(self, cluster, services):
        counted = sum(1 for status in self.status.values() if status in ("RUNNING", "STOPPING")) + self.spoil
        self.spoil = 0
        return base.service(desired=self.desired, running=counted, pending=sum(1 for arn in self.wanted if self.status[arn] == "PENDING"))

    def list_tasks(self, cluster, serviceName, desiredStatus):
        return {"taskArns": list(self.wanted)}

    def describe_tasks(self, cluster, tasks):
        seen = {"STOPPING": "RUNNING"}                 # a task ECS is stopping still reads RUNNING for a moment
        known = [base.task(arn, status=seen.get(self.status[arn], self.status[arn]), card=self.cards[arn][0]) for arn in tasks if arn in self.status]
        return {"tasks": known, "failures": [{"arn": arn, "reason": "MISSING"} for arn in tasks if arn not in self.status]}

    def describe_task_definition(self, taskDefinition):
        return base.definition()

    def describe_network_interfaces(self, NetworkInterfaceIds):
        found = [address for card, address in self.cards.values() if card == NetworkInterfaceIds[0]]
        return {"NetworkInterfaces": [{"NetworkInterfaceId": NetworkInterfaceIds[0], "Association": {"PublicIp": found[0]}}]}

    def update_service(self, cluster, service, desiredCount):
        self.counts.append(desiredCount)
        self.desired = desiredCount
        if desiredCount == 0:
            self.status.update({arn: "STOPPING" for arn in self.wanted})
            self.wanted = []
        else:
            self.made += 1
            arn = TASKS.format(self.made)
            self.wanted, self.status[arn], self.starts[arn] = [arn], "PENDING", f"s{self.made}"
            self.cards[arn], self.gate = (f"eni-{self.made:016d}", f"18.117.5.{self.made}"), {"admission": "closed", "seq": None}      # every task starts closed
        return {"service": {"serviceArn": base.SERVICE, "clusterArn": base.CLUSTER, "desiredCount": desiredCount}}

    # DynamoDB and SSM
    def get_item(self, TableName, Key, ConsistentRead):
        if Key == wmod.INTENT_KEY:
            return {"Item": {key: base.typed(value) for key, value in self.intent.items()}} if self.intent else {}
        return self.table.get_item(TableName=TableName, Key=Key, ConsistentRead=ConsistentRead)

    def update_item(self, **asked):
        return self.table.update_item(**asked)

    def get_parameter(self, Name, WithDecryption=False):
        return {"Parameter": {"Name": Name, "Value": KEY + "\n" if WithDecryption else MOVER_ID}}

    # Route 53
    def list_resource_record_sets(self, HostedZoneId, StartRecordName, MaxItems):
        return {"ResourceRecordSets": copy.deepcopy(self.sets), "IsTruncated": False, "MaxItems": MaxItems}

    def change_resource_record_sets(self, HostedZoneId, ChangeBatch):
        for change in ChangeBatch["Changes"]:
            (self.sets.remove if change["Action"] == "DELETE" else self.sets.append)(change["ResourceRecordSet"])
        self.changes.append(ChangeBatch)
        return {"ChangeInfo": {"Id": f"/change/C{len(self.changes):04d}", "Status": "PENDING"}}

    def get_change(self, Id):
        return {"ChangeInfo": {"Id": Id, "Status": "INSYNC"}}

    # the app, as backend/control.py answers its controller
    def open(self, request, timeout):
        live = self.running()
        if request.get_header("X-testrobin-control") != KEY or len(live) != 1:
            raise urllib.error.URLError(ConnectionRefusedError("nothing answers"))
        me, path = (live[0], self.starts[live[0]]), request.full_url.replace("https://app.testrobin.ai", "")
        if path == "/_control/ready":
            return Answer(200, {"ready": True, "task": me[0], "start": me[1]})
        asked = json.loads(request.data)
        self.commands.append((asked["admission"], asked["seq"], asked["task"]))
        view = lambda: {**self.gate, "task": me[0], "start": me[1], "work": dict(WORK), "busy": False}      # noqa: E731
        stale = self.gate["seq"] is not None and (asked["seq"] < self.gate["seq"] or (asked["seq"] == self.gate["seq"] and asked["admission"] != self.gate["admission"]))
        if (asked["task"], asked["start"]) != me or stale:
            raise urllib.error.HTTPError(request.full_url, 409, "Conflict", {}, io.BytesIO(json.dumps({"detail": "refused", **view()}).encode()))
        self.gate = {"admission": asked["admission"], "seq": asked["seq"]}
        return Answer(200, view())


def living():
    cloud = Cloud()
    world = wmod.World(cloud.clients(), wmod.config(base.ENVIRON), owner, mover, store, remaining=lambda: 300.0, reserve=20.0, open_=cloud.open, clock=lambda: cloud.clock)
    return cloud, world


def steps(cloud, world, until, most=60, before=None):
    """The owner stepped through this world until `until` holds of its state; a receipt handed back is handed in."""
    held, said = None, []
    for _ in range(most):
        if before:
            before(cloud.table.value(store.OWNER))
        got = owner.step(world.step(), receipt=held)
        assert got["state"] != "stale", got               # this caller holds what it hands in: its stop is still the open one
        held = got["receipt"] if got.get("receipt") is not None else None if got["state"] == "recorded" else held
        said.append(got["state"])
        cloud.tick()
        state = cloud.table.value(store.OWNER)
        if state["phase"] == "waiting":
            cloud.clock = state["deadline"] + 1
        if until(state):
            return state, said
    raise AssertionError(f"not reached in {most} steps: {said[-6:]}, phase {state['phase']}")


@pytest.mark.parametrize("lost_claim", [False, True])
def test_the_real_owner_and_mover_sleep_and_wake_through_the_world(lost_claim):
    """With `lost_claim` the answer to the park's claim is lost after it was applied: the claim is found, closed as
    never sent and made again, and the name is still changed exactly twice."""
    cloud, world = living()
    cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=NOW)}
    spoiled = []

    def lose(state):
        if lost_claim and state["phase"] == "parking" and not spoiled:
            cloud.table.mode, _ = ["lost-after"], spoiled.append(True)
    state, said = steps(cloud, world, lambda s: s["phase"] == "asleep", before=lose)
    assert "stopped" not in said and "halted" not in said and cloud.counts == [0] and cloud.running() == [] and cloud.desired == 0
    assert cloud.commands == [("closed", cloud.gate["seq"], TASKS.format(1))] and mover.canonical(NAME, cloud.sets)["mode"] == "parked"
    assert state["task"] is None and state["done"][-1]["what"] == "asleep" and world.outstanding() == 0
    cloud.intent["wake_pending"] = 1
    state, said = steps(cloud, world, lambda s: s["phase"] == "awake" and s["wake"]["served"] == 1)
    second = TASKS.format(2)
    assert "stopped" not in said and "halted" not in said and cloud.counts == [0, 1] and cloud.running() == [second]
    assert (state["task"], state["start"], state["address"]) == (second, "s2", "18.117.5.2") and cloud.gate["admission"] == "open"
    assert mover.canonical(NAME, cloud.sets)["address"] == "18.117.5.2" and len(cloud.changes) == 2 and cloud.commands[-1][0::2] == ("open", second)
    assert state["name"]["version"] == cloud.table.number(store.JOURNAL_VERSION) and state["name"]["target"] == ["live", "18.117.5.2"]
    assert spoiled == ([True] if lost_claim else []) and (not lost_claim or any(done["outcome"] == "never_sent" for done in cloud.table.value(store.JOURNAL)["done"]))


@pytest.mark.parametrize("lands", ["after the owner's write of held", "before it"])
def test_a_claim_whose_write_is_delivered_late_is_never_left_open_without_its_receipt(lands):
    """Trace 36, the function's side, through the REAL owner, mover and store. The park's claim is written and not
    answered, and the journal reads back without it. The store refuses the mover's fence, so the never-sent receipt
    goes to the owner, whose write of `held` is the fence. A claim that is delivered after that write is refused by
    its own condition, and the receipt is then let go as stale, behind the owner's write. A claim that lands before
    it makes that write fail: the caller keeps the receipt, and its hand-in closes the claim as never sent. Either
    way one change of the name goes out, by a new claim, and the app sleeps."""
    cloud, world = living()
    cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=NOW)}
    real, pending, landed = cloud.update_item, [], []

    def table(**asked):
        journals = asked["UpdateExpression"].startswith("SET #j")
        if journals and not pending and (json.loads(asked["ExpressionAttributeValues"][":j"]["S"]).get("open") or {}).get("outcome") == "dispatching":
            pending.append(copy.deepcopy(asked))        # the claim's own write: on its way, and not answered
            raise TimeoutError("no answer")
        if lands == "before it" and pending and not landed and not journals:
            landed.append(real(**pending[0]) or True)   # it lands now, before the owner's write of held
        return real(**asked)
    cloud.update_item = table
    held, said, late = None, [], []
    for _ in range(80):
        got = owner.step(world.step(), receipt=held)
        said.append(got)
        held = got["receipt"] if got.get("receipt") is not None else None if got["state"] in ("recorded", "stale") else held
        cloud.tick()
        state = cloud.table.value(store.OWNER)
        if lands != "before it" and pending and not late and state.get("held"):
            with pytest.raises(ClientError) as refused:  # delivered after the owner's write of held: its own condition refuses it
                real(**pending[0])
            late.append(refused.value.response["Error"]["Code"])
        if state["phase"] == "waiting":
            cloud.clock = state["deadline"] + 1
        if state["phase"] == "asleep":
            break
    claim = json.loads(pending[0]["ExpressionAttributeValues"][":j"]["S"])["open"]["claim"]
    closed = [done for done in cloud.table.value(store.JOURNAL)["done"] if done.get("claim") == claim]
    released = [got["released"] for got in said if got.get("released")]
    assert state["phase"] == "asleep" and state["held"] is None and len(cloud.changes) == 1 and cloud.counts == [0]
    if lands == "before it":
        assert landed == [True] and late == [] and released == [] and len(closed) == 1 and closed[0]["outcome"].startswith("refused: never sent")
        assert any(got["state"] == "recorded" for got in said) and not any(got["state"] == "stale" for got in said)
    else:
        assert late == ["ConditionalCheckFailedException"] and closed == [] and len(released) == 1
        assert released[0] == {"claim": claim, "outcome": "refused", "detail": mover.NEVER_SENT}
        assert [bool(got.get("released")) for got in said if got["state"] == "stale"] == [False, True]      # the caller's copy first, then the one the owner held


def test_the_note_of_each_change_carries_the_owners_epoch_as_its_step_read_it():
    """The adapter's contract, section 6 (v .8): the worker of a change gives its terminal receipt to the handler's
    note with the owner's epoch as THAT step read it and the invocation's request id, for the name's change (the
    park) and for the task count (the stop) alike."""
    cloud, world = living()
    noted, world.request = [], "req-1"
    world.note = lambda receipt, epoch, request: noted.append((sorted(receipt), receipt["outcome"], epoch, request)) or True
    cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=NOW)}
    steps(cloud, world, lambda s: s["phase"] == "asleep")
    assert noted == [(["claim", "detail", "outcome"], "accepted", "e1", "req-1"), (["detail", "kind", "op", "outcome"], "accepted", "e1", "req-1")]


def test_a_snapshot_refused_once_stops_that_step_alone_and_sends_nothing(cloud_asleep):
    """Trace 15's part in the world: while a task starts, the service counts a running task that no task read shows."""
    cloud, world = cloud_asleep
    cloud.intent["wake_pending"] = 1
    steps(cloud, world, lambda s: s["phase"] == "starting")
    sent = (list(cloud.counts), len(cloud.changes), len(cloud.commands))
    cloud.spoil = 1
    got = owner.step(world.step())
    assert got["state"] == "stopped" and "counts 2 running task(s) and the tasks read show 1" in got["text"]
    assert (list(cloud.counts), len(cloud.changes), len(cloud.commands)) == sent
    state, _ = steps(cloud, world, lambda s: s["phase"] == "awake")
    assert state["task"] == TASKS.format(2) and cloud.counts == [0, 1]


def test_a_started_task_that_is_not_the_deploys_record_stays_closed_and_the_wake_stays_pending(cloud_asleep):
    """Trace 21 through the real owner: the image is not the one the deploy recorded."""
    cloud, world = cloud_asleep
    cloud.table.item["deploy"] = {"S": json.dumps(dict(base.RECORD, image=base.OTHER_IMAGE))}
    cloud.intent["wake_pending"] = 1
    state, said = steps(cloud, world, lambda s: s["phase"] == "halted")
    assert "its image is not the one the deploy recorded" in state["why"] and cloud.gate == {"admission": "closed", "seq": None}
    assert state["wake"] == {"pending": 1, "served": 0} and len(cloud.changes) == 1 and cloud.commands[-1][0] == "closed"


def test_a_service_that_is_not_empty_is_never_started_on(cloud_asleep):
    """Trace 7 through the real owner: asleep, and somebody else's task runs. No start is sent."""
    cloud, world = cloud_asleep
    stray = TASKS.format(9)
    cloud.wanted, cloud.status[stray], cloud.cards[stray], cloud.starts[stray] = [stray], "RUNNING", ("eni-0000000000000009", "18.117.5.9"), "s9"
    cloud.intent["wake_pending"] = 1
    said = [owner.step(world.step())["state"] for _ in range(4)]
    assert said[0] == "latched" and set(said[1:]) == {"stopped"} and cloud.counts == [0] and cloud.commands[-1][0] == "closed"


def test_tasks_listed_while_a_stop_completes_each_owe_their_stopped_reading_through_the_world():
    """The owner's trace 27, through the REAL owner, mover, store and
    world: after an accepted stop the bound task has stopped and two replacement tasks are listed at once. The world
    names no single task and still gives both identities; the owner remembers both in that step; they leave the list
    while ECS is still taking them down, and asleep is not written until each reads STOPPED. Then the app is brought
    up again with no visitor. (The probe expected "pending" of the step that sees the two; it now records them and
    says "progress". Its last assertion, that asleep is not written, is the requirement.)"""
    cloud, world = living()
    cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=NOW)}
    state, _ = steps(cloud, world, lambda s: s["phase"] == "stopping")
    assert (state["open"]["count"], state["open"]["outcome"]) == (0, "accepted") and cloud.status[TASKS.format(1)] == "STOPPED"
    extras = [TASKS.format(8), TASKS.format(9)]
    cloud.wanted = list(extras)
    for n, arn in zip((8, 9), extras):
        cloud.status[arn], cloud.cards[arn], cloud.starts[arn] = "RUNNING", (f"eni-{n:016d}", f"18.117.5.{n}"), f"s{n}"
    snap = world.step()
    snap.load()
    snap = snap.service()
    assert snap["task"] is None and snap["listed"] == extras and snap["running"] == 2 and snap["stopped"] == [TASKS.format(1)]
    got = owner.step(world.step())
    seen = cloud.table.value(store.OWNER)
    assert got["state"] == "progress" and seen["affected"] == extras and seen["phase"] == "stopping"
    cloud.wanted = []
    for arn in extras:
        cloud.status[arn] = "DEPROVISIONING"             # gone from the list, not counted as running, and not stopped yet
    for _ in range(3):
        assert owner.step(world.step())["state"] == "pending" and cloud.table.value(store.OWNER)["phase"] == "stopping"
    cloud.status[extras[0]] = "STOPPED"
    assert owner.step(world.step())["state"] == "pending" and cloud.table.value(store.OWNER)["phase"] == "stopping"
    cloud.status[extras[1]] = "STOPPED"
    owner.step(world.step())
    asleep = cloud.table.value(store.OWNER)
    assert asleep["phase"] == "asleep" and asleep["goal"]["kind"] == "recover" and asleep["done"][-1]["also_stopped"] == extras and asleep["affected"] == []
    state, said = steps(cloud, world, lambda s: s["phase"] == "awake")
    assert "stopped" not in said and "halted" not in said and cloud.counts == [0, 1] and cloud.running() == [TASKS.format(2)]
    assert state["task"] == TASKS.format(2) and state["goal"] is None and state["wake"] == {"pending": 0, "served": 0} and cloud.gate["admission"] == "open"


def stop_with_two_more():
    """(the cloud, the world, the two): an accepted stop whose bound task has stopped, and two other tasks that the
    service lists as running at once."""
    cloud, world = living()
    cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=NOW)}
    state, _ = steps(cloud, world, lambda s: s["phase"] == "stopping")
    assert (state["open"]["count"], state["open"]["outcome"]) == (0, "accepted") and cloud.status[TASKS.format(1)] == "STOPPED"
    extras = [TASKS.format(8), TASKS.format(9)]
    cloud.wanted = list(extras)
    for n, arn in zip((8, 9), extras):
        cloud.status[arn], cloud.cards[arn], cloud.starts[arn] = "RUNNING", (f"eni-{n:016d}", f"18.117.5.{n}"), f"s{n}"
    return cloud, world, extras


@pytest.mark.parametrize("failure", ["a lost condition", "no answer, not applied", "no answer, applied"])
def test_an_observation_that_cannot_be_written_is_handed_back_and_never_forgotten_through_the_world(failure):
    """The owner's trace 29, through the REAL owner, mover, store and world: the write that records the two listed tasks loses its condition, or is not answered; then both leave
    the list while ECS is still taking them down. The step hands the observation back as a receipt bound to the stop;
    handed in, it is recorded although neither is listed any more; asleep is not written until each reads STOPPED, and
    then the app is brought up again. (The probes expected "conflict" or "store-unknown" of the step that sees the two,
    and their next step handed nothing in. The step now answers "receipt-unsaved" with the receipt, and its caller
    hands it in before anything else. Their last assertion, that asleep is not written, is the requirement.)"""
    cloud, world, extras = stop_with_two_more()
    stop, version = cloud.table.value(store.OWNER)["open"]["id"], cloud.table.number(store.OWNER_VERSION)
    if failure == "a lost condition":                    # another writer was first: the version moved under this step
        real = cloud.update_item

        def lose(**asked):
            cloud.update_item = real
            cloud.table.item[store.OWNER_VERSION] = {"N": str(version + 1)}
            return real(**asked)
        cloud.update_item = lose
    else:
        cloud.table.mode = ["raise-before" if failure == "no answer, not applied" else "lost-after"]
    got = owner.step(world.step())
    receipt, kept = got.get("receipt"), failure == "no answer, applied"
    assert got["state"] == "receipt-unsaved" and receipt == {"stop": stop, "kind": "seen", "tasks": extras} and cloud.counts == [0]
    assert cloud.table.value(store.OWNER).get("affected", []) == (extras if kept else [])
    cloud.wanted = []
    for arn in extras:
        cloud.status[arn] = "DEPROVISIONING"             # gone from the list, not counted as running, and not stopped yet
    if not kept:
        cloud.table.mode = ["raise-before"]              # the hand-in's own write is not answered either: given back again
        again = owner.step(world.step(), receipt=receipt)
        assert again["state"] == "receipt-unsaved" and again["receipt"] == receipt and "affected" not in cloud.table.value(store.OWNER)
        cloud.table.mode = ["lost-after"] if failure == "a lost condition" else []      # and once applied without an answer: found by reading
    writes = len(cloud.table.writes)
    assert owner.step(world.step(), receipt=receipt)["state"] == "recorded" and cloud.table.value(store.OWNER)["affected"] == extras
    assert len(cloud.table.writes) == writes + (0 if kept else 1)      # what is there already is found by reading, and not written again
    for _ in range(3):
        assert owner.step(world.step())["state"] == "pending" and cloud.table.value(store.OWNER)["phase"] == "stopping"
    cloud.status[extras[0]] = "STOPPED"
    assert owner.step(world.step())["state"] == "pending" and cloud.table.value(store.OWNER)["phase"] == "stopping"
    cloud.status[extras[1]] = "STOPPED"
    owner.step(world.step())
    asleep = cloud.table.value(store.OWNER)
    assert asleep["phase"] == "asleep" and asleep["goal"]["kind"] == "recover" and asleep["done"][-1]["also_stopped"] == extras
    late = owner.step(world.step(), receipt=receipt)     # handed in once more after its stop completed with both read as stopped
    assert late["state"] == "recorded" and "complete" in late["text"]
    other = owner.step(world.step(), receipt=dict(receipt, tasks=[TASKS.format(7)]))      # and one the stop never read: stale, never recorded
    assert other["state"] == "stale" and TASKS.format(7) in other["text"] and "receipt" not in other and cloud.table.value(store.OWNER) == asleep
    state, said = steps(cloud, world, lambda s: s["phase"] == "awake")
    assert "stopped" not in said and "halted" not in said and cloud.counts == [0, 1] and state["goal"] is None and cloud.gate["admission"] == "open"


def test_a_stop_is_not_complete_while_the_service_still_lists_the_stopped_task_through_the_world():
    """The owner's trace 32: the bound task reads STOPPED and
    ListTasks still names it, every count 0. The stop's completion rests on the same empty service as every start."""
    cloud, world = living()
    cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=NOW)}
    steps(cloud, world, lambda s: s["phase"] == "stopping")
    bound = TASKS.format(1)
    cloud.wanted = [bound]
    assert cloud.status[bound] == "STOPPED"
    env = world.step()
    env.load()
    snap = env.service()
    assert snap["listed"] == [bound] and snap["stopped"] == [bound] and snap["task"] is None and not owner.empty(snap)
    assert (snap["running"], snap["pending"], snap["desired"]) == (0, 0, 0)
    for _ in range(3):
        got = owner.step(world.step())
        assert got["state"] == "pending" and "1 listed" in got["text"] and cloud.table.value(store.OWNER)["phase"] == "stopping"
    cloud.wanted = []
    owner.step(world.step())
    asleep = cloud.table.value(store.OWNER)
    assert asleep["phase"] == "asleep" and asleep["goal"] is None and asleep["done"][-1]["also_stopped"] == []


@pytest.fixture
def cloud_asleep():
    cloud, world = living()
    cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=NOW)}
    steps(cloud, world, lambda s: s["phase"] == "asleep")
    return cloud, world


def test_a_start_that_answers_after_the_world_went_on_is_settled_by_its_own_late_receipt(cloud_asleep, monkeypatch):
    """The start's answer comes after the world
    went on without the call. The operation is journalled as unanswered and nothing else is sent; when the call returns,
    its validated success is kept as the receipt of exactly that operation, by its id; handed in, it takes the owner
    out of unresolved and the wake goes on to the task that start made (the owner's contract, I3, trace 30)."""
    cloud, world = cloud_asleep
    cloud.intent["wake_pending"] = 1
    release, real = threading.Event(), cloud.update_service
    cloud.update_service = lambda **asked: release.wait(5) and real(**asked)
    monkeypatch.setattr(wmod, "CHANGE_SECONDS", 0.05)
    world.remaining = lambda: world.reserve + 0.05
    said = [owner.step(world.step())["state"] for _ in range(2)]      # the wake is latched; then the start is journalled and sent
    state = cloud.table.value(store.OWNER)
    assert said == ["latched", "unresolved"] and state["open"]["outcome"] == "unknown" and world.outstanding() == 1 and cloud.counts == [0]
    assert owner.step(world.step())["state"] == "unresolved" and world.late() == []
    release.set()
    assert world.settle(2) == 0 and cloud.counts == [0, 1]
    receipts = world.late()
    assert receipts == [{"op": state["open"]["id"], "kind": "scale", "outcome": "accepted", "detail": "the service answered with the desired count 1"}]
    assert cloud.table.value(store.OWNER)["phase"] == "unresolved" and world.late() == []      # held by its caller, it has settled nothing yet
    world.remaining = lambda: 300.0
    got = owner.step(world.step(), receipt=receipts[0])
    after = cloud.table.value(store.OWNER)
    assert got["state"] == "recorded" and (after["phase"], after["open"]["outcome"], after["why"]) == ("starting", "accepted", None)
    state, said = steps(cloud, world, lambda s: s["phase"] == "awake")
    assert "stopped" not in said and "halted" not in said and cloud.counts == [0, 1] and state["task"] == TASKS.format(2) and state["wake"]["served"] == 1


def test_a_name_change_that_answers_after_the_world_went_on_is_recorded_by_its_own_late_receipt(monkeypatch):
    """Trace 31 through the real owner, mover, store and world: the park's one request is answered after the world went
    on. The claim is recorded as unanswered, which the insync rule can never settle; the late acceptance, bound to that
    claim, is recorded with its change id, and the change is then confirmed by that id. One request went out."""
    cloud, world = living()
    cloud.intent = {"seq": 1, "op": base.op("sleep", seq=1, at=NOW)}
    steps(cloud, world, lambda s: s["phase"] == "parking")
    release, real = threading.Event(), cloud.change_resource_record_sets
    cloud.change_resource_record_sets = lambda **asked: release.wait(5) and real(**asked)
    monkeypatch.setattr(wmod, "CHANGE_SECONDS", 0.05)
    world.remaining = lambda: world.reserve + 0.05
    for _ in range(6):
        got = owner.step(world.step())
        if got["state"] == "unresolved":
            break
    journal = cloud.table.value(store.JOURNAL)
    assert got["state"] == "unresolved" and (journal["open"]["outcome"], journal["open"]["id"]) == ("unanswered", None) and world.outstanding() == 1 and cloud.changes == []
    assert owner.step(world.step())["state"] == "unresolved" and world.late() == []      # the insync rule settles no change without an id
    release.set()
    assert world.settle(2) == 0 and len(cloud.changes) == 1
    receipts = world.late()
    assert receipts == [{"claim": journal["open"]["claim"], "outcome": "accepted", "detail": "/change/C0001"}]
    world.remaining = lambda: 300.0
    got = owner.step(world.step(), receipt=receipts[0])
    journal = cloud.table.value(store.JOURNAL)
    assert got["state"] == "recorded" and (journal["open"]["outcome"], journal["open"]["id"]) == ("accepted", "/change/C0001")
    state, said = steps(cloud, world, lambda s: s["phase"] == "asleep")
    assert "stopped" not in said and len(cloud.changes) == 1 and mover.canonical(NAME, cloud.sets)["mode"] == "parked"
    assert cloud.table.value(store.JOURNAL)["published"]["id"] == "/change/C0001" and cloud.counts == [0]


def test_a_refused_task_count_is_said_from_the_real_exception_through_the_owner(cloud_asleep):
    cloud, world = cloud_asleep
    refuse = ClientError({"Error": {"Code": "ServiceNotActiveException", "Message": "inactive"}}, "UpdateService")
    cloud.update_service = lambda **asked: (_ for _ in ()).throw(refuse)
    cloud.intent["wake_pending"] = 1
    state, said = steps(cloud, world, lambda s: s["phase"] == "halted")
    assert "ServiceNotActiveException" in state["why"] and state["open"] is None and state["wake"]["pending"] == 1 and cloud.counts == [0]
