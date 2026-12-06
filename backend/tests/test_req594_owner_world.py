"""REQ-594 step 6 part 4 (b), b2.1b: the world of the function that runs the owner (deploy/aws/lifecycle/owner_world.py),
TC-REQ-594-81. The adapter's contract, sections 4 and 10 (the step 6 adapter design, v .5).

The clients are boto3's own, each under botocore's Stubber: a request that does not have the real operation's
parameters, or an answer that is not of the real operation's shape, fails the case, and an error is raised as the
SDK raises it (a modeled exception where the service models one). Nothing is sent: a call that is not stubbed fails,
and the clients' endpoint is a closed local port. The HTTPS reader and a whole sleep and wake are in the cycle suite.
"""
import datetime
import importlib.util
import threading
import time
from pathlib import Path

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import Stubber

AWS = Path(__file__).resolve().parents[2] / "deploy" / "aws"


def load(name, folder=AWS / "lifecycle"):
    spec = importlib.util.spec_from_file_location(f"world_suite_{name}", folder / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wmod, store, owner, mover = load("owner_world"), load("owner_store"), load("owner"), load("origin_mover")
REGION, ACCOUNT = "us-east-2", "123456789012"
SERVICE = f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/testrobin/testrobin"
CLUSTER = f"arn:aws:ecs:{REGION}:{ACCOUNT}:cluster/testrobin"
DEFINITION = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/testrobin:66"
IMAGE = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/testrobin@sha256:" + "ab" * 32
TASK, OTHER, OLD = (f"arn:aws:ecs:{REGION}:{ACCOUNT}:task/testrobin/" + digit * 32 for digit in "123")
CARD, IP, ZONE, NAME, MARK = "eni-0123456789abcdef0", "18.117.5.9", "Z0123456789ABC", "origin.app.testrobin.ai.", "/testrobin/origin/handed-over"
RECORD = {"definition": DEFINITION, "image": IMAGE, "at": "2026-12-03T09:00:00Z"}
ENVIRON = {"LIFECYCLE_TABLE": "testrobin-lifecycle", "ECS_SERVICE_ARN": SERVICE, "APP_URL": "https://app.testrobin.ai", "CONTROL_CREDENTIAL_PARAM": "/testrobin/CONTROL",
           "ORIGIN_ZONE_ID": ZONE, "ORIGIN_NAME": NAME, "HANDOVER_MARK_PARAM": MARK}
NOW = 1_800_000_000.0
WHEN = datetime.datetime(2026, 12, 3, tzinfo=datetime.timezone.utc)
ONCE = Config(retries={"total_max_attempts": 1}, connect_timeout=1, read_timeout=1)
REAL = {name: boto3.client(name, region_name=REGION, endpoint_url="https://localhost:1", config=ONCE) for name in ("ecs", "ec2", "dynamodb", "ssm", "route53")}
ASKED = {"cluster": "testrobin", "services": ["testrobin"]}


def refuse_open(request, timeout):
    raise AssertionError("this case asks nothing of the app")


@pytest.fixture
def cloud():
    """(the world, the stubbers by client). Every stubbed answer must have been asked for when the case ends."""
    stubs = {name: Stubber(client) for name, client in REAL.items()}
    for stub in stubs.values():
        stub.activate()
    world = wmod.World(REAL, wmod.config(ENVIRON), owner, mover, store, remaining=lambda: 300.0, reserve=20.0, open_=refuse_open, clock=lambda: NOW)
    yield world, stubs
    for stub in stubs.values():
        stub.deactivate()
        stub.assert_no_pending_responses()


def service(desired=1, running=1, pending=0, **more):
    return {"services": [{"serviceArn": SERVICE, "clusterArn": CLUSTER, "status": "ACTIVE", "desiredCount": desired, "runningCount": running,
                          "pendingCount": pending, "taskDefinition": DEFINITION, **more}], "failures": []}


def task(arn=TASK, status="RUNNING", card=CARD, attached="ATTACHED", **more):
    cards = [{"id": "a1", "type": "ElasticNetworkInterface", "status": attached, "details": [{"name": "subnetId", "value": "subnet-1"}, {"name": "networkInterfaceId", "value": card}]}]
    return {"taskArn": arn, "taskDefinitionArn": DEFINITION, "lastStatus": status, "desiredStatus": "RUNNING", "attachments": cards, **more}


def definition(arn=DEFINITION, closed=True, containers=None, **container):
    env = [{"name": "TESTROBIN_ENV", "value": "production"}] + ([{"name": "ADMISSION_AT_START", "value": "closed"}] if closed else [])
    one = {"name": "app", "image": IMAGE, "environment": env, "secrets": [{"name": "DATABASE_URL", "valueFrom": "arn:aws:ssm:x"}], **container}
    return {"taskDefinition": {"taskDefinitionArn": arn, "containerDefinitions": containers or [one]}}


def card(address=IP, **more):
    return {"NetworkInterfaces": [{"NetworkInterfaceId": CARD, **({"Association": {"PublicIp": address}} if address else {}), **more}]}


def credential(stubs):
    stubs["ssm"].add_response("get_parameter", {"Parameter": {"Name": "/testrobin/CONTROL", "Value": "f" * 64}}, {"Name": "/testrobin/CONTROL", "WithDecryption": True})


def see(stubs, listed=(TASK,), tasks=None, failures=(), asked=(), svc=None, launch=True, interface=True, only_the_service=False):
    """Queue the answers of one snapshot, each with the exact request it must be the answer to."""
    ecs, every = stubs["ecs"], list(listed) + [arn for arn in asked if arn not in listed]
    ecs.add_response("describe_services", svc or service(), ASKED)
    if only_the_service:
        return
    ecs.add_response("list_tasks", {"taskArns": list(listed)}, {"cluster": "testrobin", "serviceName": "testrobin", "desiredStatus": "RUNNING"})
    if every:
        ecs.add_response("describe_tasks", {"tasks": [task(arn) for arn in listed] if tasks is None else tasks, "failures": list(failures)}, {"cluster": "testrobin", "tasks": every})
    if launch:
        ecs.add_response("describe_task_definition", definition() if launch is True else launch, {"taskDefinition": DEFINITION})
    if interface:
        stubs["ec2"].add_response("describe_network_interfaces", card() if interface is True else interface, {"NetworkInterfaceIds": [CARD]})


def test_the_settings_are_all_there_or_the_function_stops():
    cfg = wmod.config(ENVIRON)
    assert (cfg["cluster"], cfg["service"], cfg["cluster_arn"], cfg["table"]) == ("testrobin", "testrobin", CLUSTER, "testrobin-lifecycle")
    for bend, why in (({"HANDOVER_MARK_PARAM": ""}, "HANDOVER_MARK_PARAM not set"), ({"ECS_SERVICE_ARN": f"arn:aws:ecs:{REGION}:{ACCOUNT}:service/testrobin"}, "long form"),
                      ({"APP_URL": "https://app.testrobin.ai/"}, "exactly"), ({"APP_URL": "http://app.testrobin.ai"}, "exactly"), ({"ORIGIN_NAME": "origin.app.testrobin.ai"}, "final dot")):
        with pytest.raises(RuntimeError, match=why):
            wmod.config(dict(ENVIRON, **bend))


def test_one_running_task_is_read_with_its_definition_its_address_and_the_deploys_record(cloud):
    world, stubs = cloud
    see(stubs)
    assert world.service([TASK], RECORD) == {"task": TASK, "definition": DEFINITION, "address": IP, "listed": [TASK], "running": 1, "pending": 0, "desired": 1, "selected": DEFINITION,
                                             "closed_at_start": True, "restartable": False, "unadoptable": None, "stopped": []}
    see(stubs, launch=False)                         # a revision does not change: its definition is read once per container
    snap = world.service([TASK, TASK], RECORD)
    assert snap["task"] == TASK and owner.settled(snap) is None and owner.acceptable(snap) is None and not owner.empty(snap)


@pytest.mark.parametrize("what, listed, tasks, svc, shows", [
    ("two running tasks, as in every replacement", (TASK, OTHER), None, service(running=2), {"task": None, "running": 2}),
    ("one pending task and none running, nothing wanted", (TASK,), [task(status="PENDING")], service(desired=0, running=0, pending=1), {"task": None, "pending": 1, "desired": 0}),
    ("one listed task that is still provisioning", (TASK,), [task(status="PROVISIONING")], service(running=0, pending=1), {"task": None}),
    ("no task at all", (), None, service(desired=0, running=0), {"task": None, "running": 0, "desired": 0}),
])
def test_not_exactly_one_running_task_is_never_a_task_and_only_an_empty_service_is_empty(cloud, what, listed, tasks, svc, shows):
    """Trace 7 and the owner's empty(): two running tasks, or one pending, read as no single task, and are not "no task"."""
    world, stubs = cloud
    see(stubs, listed=listed, tasks=tasks, svc=svc, launch=False, interface=False)
    snap = world.service([], RECORD)
    assert {key: snap[key] for key in shows} == shows and snap["definition"] is None and snap["address"] is None
    assert snap["listed"] == list(listed)                # every listed identity is given, also when no single task is named
    assert owner.empty(snap) is (what == "no task at all") and (owner.settled(snap) is not None)


@pytest.mark.parametrize("what, queue, why", [
    ("the service is not ACTIVE", dict(svc=service(status="DRAINING"), only_the_service=True), "one ACTIVE service"),
    ("the answer is another service's", dict(svc=service(serviceArn=SERVICE + "2"), only_the_service=True), "one ACTIVE service"),
    ("the answer is another cluster's", dict(svc=service(clusterArn=CLUSTER + "2"), only_the_service=True), "one ACTIVE service"),
    ("the service's read has a failure", dict(svc={"services": [], "failures": [{"arn": SERVICE, "reason": "MISSING"}]}, only_the_service=True), "one ACTIVE service"),
    ("the service is there and the answer names a failure too", dict(svc=dict(service(), failures=[{"arn": SERVICE, "reason": "MISSING"}]), only_the_service=True), "one ACTIVE service"),
    ("a count that is no whole number", dict(svc=service(pending=-1), only_the_service=True), "counts or its task definition"),
    ("a described task without its status", dict(tasks=[{"taskArn": TASK, "taskDefinitionArn": DEFINITION}]), "without its status"),
    ("a listed task is missing from the description", dict(listed=(TASK, OTHER), tasks=[task()], svc=service(running=2)), "missing from the tasks' description"),
    ("a listed task has a failure", dict(tasks=[task()], failures=[{"arn": TASK, "reason": "MISSING"}]), "missing from the tasks' description"),
    ("a task is described twice", dict(tasks=[task(), task()]), "a task twice"),
    ("a task that was not asked is described", dict(tasks=[task(), task(OTHER)]), "not asked"),
    ("a failure names a task that was not asked", dict(failures=[{"arn": OTHER, "reason": "MISSING"}]), "missing from the tasks' description"),
    ("the service counts a running task that no task read shows", dict(svc=service(running=2)), "counts 2 running"),
    ("the tasks show a running task the service does not count", dict(svc=service(running=0)), "counts 0 running"),
])
def test_a_snapshot_that_does_not_agree_with_itself_is_unreadable(cloud, what, queue, why):
    world, stubs = cloud
    see(stubs, **dict(dict(launch=False, interface=False), **queue))
    with pytest.raises(owner.Unreadable, match=why):
        world.service([], RECORD)


def test_more_tasks_than_one_answer_and_a_read_that_fails_or_is_late_are_unreadable(cloud, monkeypatch):
    world, stubs = cloud
    stubs["ecs"].add_response("describe_services", service(), ASKED)
    stubs["ecs"].add_response("list_tasks", {"taskArns": [TASK], "nextToken": "more"})
    with pytest.raises(owner.Unreadable, match="one whole list"):
        world.service([], RECORD)
    for listing, asked, why in (({"taskArns": [TASK, TASK]}, [], "one whole list"), ({"taskArns": [TASK]}, [OLD[:-3] + f"{n:03d}" for n in range(100)], r"more tasks than one read covers \(101\)")):
        stubs["ecs"].add_response("describe_services", service(), ASKED)
        stubs["ecs"].add_response("list_tasks", listing)
        with pytest.raises(owner.Unreadable, match=why):
            world.service(asked, RECORD)
    stubs["ecs"].add_client_error("describe_services", service_error_code="ThrottlingException")
    with pytest.raises(owner.Unreadable, match=r"the service could not be read \(ThrottlingException\)"):
        world.service([], RECORD)
    monkeypatch.setattr(wmod, "READ_SECONDS", 0.05)
    world.ecs = type("Slow", (), {"describe_services": lambda self, **asked: time.sleep(0.4)})()
    with pytest.raises(owner.Unreadable, match="no answer within 0.05 s"):
        world.service([], RECORD)
    assert world.outstanding() == 0                  # a read left behind changes nothing and is not waited for
    for asked in ("a task", [TASK, ""], [None]):
        with pytest.raises(owner.Unreadable, match="no ARN"):
            world.service(asked, RECORD)


def test_stopped_is_said_only_of_an_asked_task_that_reads_stopped(cloud):
    """Trace 8. The bound task read as stopped; a task ECS no longer knows is NOT stopped, and it does not spoil the read."""
    world, stubs = cloud
    gone = dict(listed=(), svc=service(desired=0, running=0), launch=False, interface=False)
    see(stubs, asked=[TASK, OLD], tasks=[task(status="STOPPED"), task(OLD, status="DEPROVISIONING")], **gone)
    snap = world.service([TASK, OLD], RECORD)
    assert snap["stopped"] == [TASK] and owner.empty(snap)
    see(stubs, asked=[TASK, OLD], tasks=[task(OLD, status="STOPPED")], failures=[{"arn": TASK, "reason": "MISSING"}], **gone)
    assert world.service([TASK, OLD], RECORD)["stopped"] == [OLD]
    see(stubs, asked=[TASK], tasks=[], **gone)                           # neither described nor failed: not stopped either
    assert world.service([TASK], RECORD)["stopped"] == []
    see(stubs, asked=[TASK], tasks=[task(status="STOPPED")], failures=[{"arn": TASK, "reason": "MISSING"}], **gone)
    assert world.service([TASK], RECORD)["stopped"] == []                 # stopped AND failed in one answer is no positive reading


def test_the_tasks_asked_about_are_the_bound_one_and_those_of_the_stop_from_the_owners_state_as_last_read(cloud):
    world, stubs = cloud
    item = type("Step", (), {"state": {"task": TASK, "affected": [OLD]}, "deploy": RECORD, "owner_load": None, "owner_save": None})()
    see(stubs, listed=(), asked=[TASK, OLD], tasks=[task(status="STOPPED"), task(OLD, status="STOPPED")], svc=service(desired=0, running=0), launch=False, interface=False)
    assert wmod.Env(world, item).service()["stopped"] == [TASK, OLD]
    item.state = {"task": None, "affected": "a task"}
    with pytest.raises(owner.Unreadable, match="another shape"):
        wmod.Env(world, item).service()
    item.state = None                               # before activation there is no state, and nothing to ask about
    see(stubs, listed=(), svc=service(desired=0, running=0), launch=False, interface=False)
    assert wmod.Env(world, item).service()["stopped"] == []


def test_a_task_that_is_being_stopped_is_read_by_its_arn_and_counted(cloud):
    """The old task is no longer listed (ECS wants it stopped) and still runs: read by its ARN, it explains the count."""
    world, stubs = cloud
    see(stubs, listed=(OTHER,), asked=[TASK], tasks=[task(OTHER), task(TASK, desiredStatus="STOPPED")], svc=service(running=2))
    snap = world.service([TASK], RECORD)
    assert snap["task"] == OTHER and snap["running"] == 2 and snap["stopped"] == [] and owner.settled(snap) is not None


@pytest.mark.parametrize("what, interface, address", [
    ("an interface without a public address", card(address=None), None),
    ("an address that is not a global one", card(address="10.0.0.5"), None),
    ("a public address", card(address="3.14.15.92"), "3.14.15.92"),
])
def test_the_address_is_none_only_on_a_positive_reading(cloud, what, interface, address):
    world, stubs = cloud
    see(stubs, interface=interface)
    snap = world.service([], RECORD)
    assert snap["address"] == address and (owner.acceptable(snap) is None) is (address is not None)


@pytest.mark.parametrize("what, tasks, interface, why", [
    ("a task without an attached interface", [task(attached="ATTACHING")], False, "exactly one attached network interface"),
    ("a task with two interfaces", [dict(task(), attachments=task()["attachments"] * 2)], False, "exactly one attached network interface"),
    ("a task without any", [dict(task(), attachments=[])], False, "exactly one attached network interface"),
    ("the answer is another interface's", None, {"NetworkInterfaces": [{"NetworkInterfaceId": "eni-0000000000000000f"}]}, "did not read as the one asked"),
    ("no interface in the answer", None, {"NetworkInterfaces": []}, "did not read as the one asked"),
    ("an address that is no IPv4 address", None, card(address="2600:1f16::1"), "not an IPv4 address"),
])
def test_an_address_that_could_not_be_read_is_unreadable_and_not_no_address(cloud, what, tasks, interface, why):
    world, stubs = cloud
    see(stubs, tasks=tasks, interface=interface)
    with pytest.raises(owner.Unreadable, match=why):
        world.service([], RECORD)
    see(stubs, launch=False, interface=False)
    stubs["ec2"].add_client_error("describe_network_interfaces", service_error_code="InvalidNetworkInterfaceID.NotFound")
    with pytest.raises(owner.Unreadable, match=r"network interface could not be read \(InvalidNetworkInterfaceID.NotFound\)"):
        world.service([], RECORD)


OTHER_IMAGE = IMAGE[:-4] + "0000"
LAUNCHES = [
    ("the reviewed launch", definition(), RECORD, None, True, False),
    ("a command of its own", definition(command=["uvicorn", "x:app"]), RECORD, "a command of its own", True, False),
    ("an entry point of its own", definition(entryPoint=["/bin/sh"]), RECORD, "an entry point of its own", True, False),
    ("two containers", definition(containers=[{"name": "app", "image": IMAGE}, {"name": "side", "image": IMAGE}]), RECORD, "2 containers", False, False),
    ("a restart policy", definition(restartPolicy={"enabled": True}), RECORD, None, True, True),
    ("a restart policy that is off", definition(restartPolicy={"enabled": False}), RECORD, None, True, False),
    ("no closed start", definition(closed=False), RECORD, None, False, False),
    ("an open start", definition(closed=False, environment=[{"name": "ADMISSION_AT_START", "value": "open"}]), RECORD, None, False, False),
    ("the closed start said twice", definition(environment=[{"name": "ADMISSION_AT_START", "value": "closed"}] * 2), RECORD, None, False, False),
    ("no deploy record", definition(), None, "no deploy has recorded", True, False),
    ("a record for another definition", definition(), dict(RECORD, definition=DEFINITION[:-2] + "65"), "not the task definition the deploy recorded", True, False),
    ("an image by another digest than the record's (trace 21)", definition(image=OTHER_IMAGE), RECORD, "its image is not the one the deploy recorded", True, False),
    ("an image by tag", definition(image=IMAGE.split("@")[0] + ":2026.12.03"), RECORD, "its image is not the one the deploy recorded", True, False),
]


@pytest.mark.parametrize("what, launch, record, problem, closed, restartable", LAUNCHES, ids=[row[0] for row in LAUNCHES])
def test_a_task_is_the_reviewed_launch_only_by_its_definition_and_the_deploys_record(cloud, what, launch, record, problem, closed, restartable):
    world, stubs = cloud
    see(stubs, launch=launch)
    snap = world.service([], record)
    assert (snap["closed_at_start"], snap["restartable"]) == (closed, restartable)
    assert (snap["unadoptable"] is None) if problem is None else (problem in snap["unadoptable"])
    assert (owner.acceptable(snap) is None) is (what in ("the reviewed launch", "a restart policy that is off"))


@pytest.mark.parametrize("what, override, problem", [
    ("a command", {"command": ["supervisord", "-n"]}, "a command of its own"),
    ("an environment that opens the start", {"environment": [{"name": "ADMISSION_AT_START", "value": "open"}]}, "an environment of its own"),
    ("environment files", {"environmentFiles": [{"value": "arn:aws:s3:::bucket/app.env", "type": "s3"}]}, "environment files of its own"),
    ("only the container's name", {}, None),
    ("empty lists", {"command": [], "environment": []}, None),
])
def test_a_running_task_that_overrides_its_container_is_not_the_reviewed_launch(cloud, what, override, problem):
    """The definition is the reviewed one, and the task itself replaces what runs or how it starts."""
    world, stubs = cloud
    see(stubs, tasks=[task(overrides={"containerOverrides": [{"name": "app", **override}], "inferenceAcceleratorOverrides": []})])
    snap = world.service([], RECORD)
    assert snap["closed_at_start"] is (problem is None) and (owner.acceptable(snap) is None) is (problem is None)
    assert snap["unadoptable"] is None if problem is None else snap["unadoptable"] == f"the running task overrides its container with {problem}"


def test_a_closed_start_beside_an_injected_value_of_that_name_is_not_closed(cloud):
    world, stubs = cloud
    hidden = {"secrets": [{"name": "ADMISSION_AT_START", "valueFrom": "arn:aws:ssm:x"}]}
    see(stubs, launch=definition(**hidden))
    assert world.service([], RECORD)["closed_at_start"] is False


@pytest.mark.parametrize("record", [{}, dict(RECORD, extra=1), {k: v for k, v in RECORD.items() if k != "at"}, dict(RECORD, image=IMAGE.split("@")[0] + ":latest"),
                                    dict(RECORD, definition="testrobin:66"), dict(RECORD, at=""), "testrobin:66", [RECORD]])
def test_a_deploy_record_that_does_not_read_is_unknown_and_no_mismatch(cloud, record):
    """No record is a positive finding (the row above). A record of another form asks nothing and halts nothing."""
    world, _ = cloud
    with pytest.raises(owner.Unreadable, match="deploy's record"):
        world.service([], record)


def test_a_definition_that_does_not_read_as_the_one_asked_is_unreadable_and_is_not_kept(cloud):
    world, stubs = cloud
    for launch, why in ((definition(arn=DEFINITION[:-2] + "65"), "the one asked"), ({"taskDefinition": {"taskDefinitionArn": DEFINITION, "containerDefinitions": []}}, "the one asked"),
                        (definition(containers=[{"name": "app"}]), "a container")):
        see(stubs, launch=launch, interface=False)
        with pytest.raises(owner.Unreadable, match=why):
            world.service([], RECORD)
    see(stubs)                                       # nothing of them was kept: the definition is asked again
    assert world.service([], RECORD)["unadoptable"] is None


# --- the task count ---------------------------------------------------------------------------------------------------

SCALE = {"cluster": "testrobin", "service": "testrobin", "desiredCount": 0}
OP, CLAIM = "op-1", "c" * 32                         # the owner's operation and the mover's claim a change is bound to


def scaled(count=0, **more):
    return {"service": {"serviceArn": SERVICE, "clusterArn": CLUSTER, "desiredCount": count, **more}}


def test_the_task_count_is_one_request_with_the_cluster_the_service_and_the_count(cloud):
    world, stubs = cloud
    stubs["ecs"].add_response("update_service", scaled(0), SCALE)
    assert world.scale(0, OP) == ("accepted", "the service answered with the desired count 0")
    stubs["ecs"].add_response("update_service", scaled(1), dict(SCALE, desiredCount=1))
    assert world.scale(1, OP)[0] == "accepted"


@pytest.mark.parametrize("code", wmod.SCALE_REFUSED)
def test_a_refusal_is_the_services_own_exception_of_that_call(cloud, code):
    """Trace 6: each refused row from the real exception class, which carries its structured error."""
    world, stubs = cloud
    stubs["ecs"].add_client_error("update_service", service_error_code=code, expected_params=SCALE)
    with pytest.raises(getattr(REAL["ecs"].exceptions, code)):
        REAL["ecs"].update_service(**SCALE)
    stubs["ecs"].add_client_error("update_service", service_error_code=code, expected_params=SCALE)
    assert world.scale(0, OP) == ("refused", code)


@pytest.mark.parametrize("code", ["ThrottlingException", "ServerException", "ClientException", "UnsupportedFeatureException", "InternalFailure"])
def test_every_other_error_of_the_task_count_is_unknown(cloud, code):
    world, stubs = cloud
    stubs["ecs"].add_client_error("update_service", service_error_code=code)
    assert world.scale(0, OP) == ("unknown", code)
    if code == "ThrottlingException":                # the ECS client models no such class: it comes as a plain ClientError
        stubs["ecs"].add_client_error("update_service", service_error_code=code)
        with pytest.raises(ClientError) as raised:
            REAL["ecs"].update_service(**SCALE)
        assert type(raised.value) is ClientError


@pytest.mark.parametrize("answer", [scaled(1), scaled(0, serviceArn=SERVICE + "2"), scaled(0, clusterArn=CLUSTER + "2"), {"service": {"serviceArn": SERVICE, "clusterArn": CLUSTER}}, {}])
def test_a_success_that_does_not_name_this_service_with_the_count_asked_is_unknown(cloud, answer):
    world, stubs = cloud
    stubs["ecs"].add_response("update_service", answer, SCALE)
    assert world.scale(0, OP) == ("unknown", "the answer does not name this service with the count asked")


def test_a_refusal_is_read_from_the_structured_error_and_not_from_a_name(cloud):
    world, _ = cloud
    named = type("ClusterNotFoundException", (Exception,), {})          # the class's name alone proves nothing

    def fail(**asked):
        raise named("no such cluster")
    world.ecs = type("Ecs", (), {"update_service": staticmethod(fail)})()
    assert world.scale(0, OP) == ("unknown", "ClusterNotFoundException")
    for count in (2, -1, True, "0", None):
        assert world.scale(count, OP)[0] == "unsent"


def test_without_room_for_the_change_and_its_receipt_nothing_is_sent(cloud):
    world, stubs = cloud                             # no change is stubbed: a request would fail the case
    world.remaining = lambda: wmod.CHANGE_SECONDS + world.reserve - 0.1
    assert world.scale(0, OP) == ("unsent", "the invocation's time is too short for the change and its receipt")
    assert world.names.send({"Changes": []}, CLAIM) == ("unsent", "the invocation's time is too short for the change and its receipt")
    world.remaining = lambda: wmod.HTTP_SECONDS + world.reserve - 0.1
    credential(stubs)
    command = {"admission": "closed", "task": TASK, "start": "s1", "seq": 3}
    assert world.gate(command) == ("unanswered", "not sent: the invocation's time is too short for it")
    world.fresh()                                    # the credential's read itself uses time, and the check comes after it
    left = [wmod.HTTP_SECONDS + world.reserve + 1]
    world.remaining = lambda: left[0]
    world.ssm = type("Ssm", (), {"get_parameter": lambda self, **asked: left.__setitem__(0, world.reserve - 1) or {"Parameter": {"Value": "f" * 64}}})()
    assert world.gate(command) == ("unanswered", "not sent: the invocation's time is too short for it") and left == [world.reserve - 1]


def test_a_change_the_world_went_on_without_is_unknown_and_nothing_new_is_sent_until_it_has_returned(cloud, monkeypatch):
    world, stubs = cloud
    monkeypatch.setattr(wmod, "CHANGE_SECONDS", 0.05)
    world.reserve, world.remaining, release, calls = 0.0, (lambda: 0.05), threading.Event(), []

    def slow(**asked):
        calls.append(asked)
        release.wait(5)
        return scaled(0)
    real, world.ecs = world.ecs, type("Ecs", (), {"update_service": staticmethod(slow)})()
    assert world.scale(0, OP) == ("unknown", "no answer within 0.05 s") and world.outstanding() == 1
    assert world.scale(1, "op-2") == ("unsent", "an earlier change of this function has not returned") and len(calls) == 1
    assert world.names.send({"Changes": []}, CLAIM)[0] == "unsent"
    credential(stubs)
    assert world.gate({"admission": "open", "task": TASK, "start": "s1", "seq": 4}) == ("unanswered", "not sent: an earlier change of this function has not returned")
    assert world.settle(0.05) == 1                    # the handler waits for it, within what it has
    release.set()
    assert world.settle(2) == 0 and world.outstanding() == 0
    world.ecs = real
    stubs["ecs"].add_response("update_service", scaled(1), dict(SCALE, desiredCount=1))
    assert world.scale(1, "op-2")[0] == "accepted"
    release.clear()                                  # and the same for a change of the name that is left behind
    world.r53 = type("Names", (), {"change_resource_record_sets": staticmethod(slow)})()
    assert world.names.send({"Changes": []}, CLAIM) == ("unknown", "no answer within 0.05 s") and world.outstanding() == 1 and len(calls) == 2
    assert world.scale(0, "op-3") == ("unsent", "an earlier change of this function has not returned")
    release.set()
    assert world.settle(2) == 0


def test_a_change_is_waited_for_until_the_invocations_one_deadline_and_begun_only_with_its_least_time(cloud, monkeypatch):
    """The bound named for a change is the least time it is BEGUN with, never its longest. It is
    waited for as long as the invocation has beyond the receipt's path, read immediately before the request."""
    world, _ = cloud
    monkeypatch.setattr(wmod, "CHANGE_SECONDS", 0.1)
    release, calls = threading.Event(), []

    def slow(**asked):
        calls.append(asked)
        release.wait(5)
        return scaled(0)
    world.ecs, world.r53 = type("Ecs", (), {"update_service": staticmethod(slow)})(), type("Names", (), {"change_resource_record_sets": staticmethod(slow)})()
    world.remaining = lambda: world.reserve + 0.09    # less than the least time: not begun
    assert world.scale(0, OP)[0] == "unsent" and world.names.send(BATCH, CLAIM)[0] == "unsent" and calls == []
    world.remaining = lambda: world.reserve + 0.35    # begun, and then waited for until the deadline, not for the least time
    began = time.monotonic()
    assert world.scale(0, OP) == ("unknown", "no answer within 0.35 s") and 0.3 <= time.monotonic() - began < 1.5 and len(calls) == 1
    release.set()
    assert world.settle(2) == 0
    release.clear()
    began = time.monotonic()
    assert world.names.send(BATCH, CLAIM) == ("unknown", "no answer within 0.35 s") and 0.3 <= time.monotonic() - began < 1.5 and len(calls) == 2
    release.set()
    assert world.settle(2) == 0
    left = [world.reserve + 5.0]                      # the remaining time is read AFTER every preparation: here the look at what is outstanding
    world.remaining, looked = (lambda: left[0]), world.outstanding
    world.outstanding = lambda: left.__setitem__(0, world.reserve + 0.05) or looked()
    assert world.scale(1, "op-2")[0] == "unsent" and world.names.send(BATCH, CLAIM)[0] == "unsent" and len(calls) == 2


def failure(client, code, operation):
    """The SDK's own exception for that code, as the client raises it (a modeled class where the service models one)."""
    kind = getattr(REAL[client].exceptions, code, ClientError)
    return kind({"Error": {"Code": code, "Message": "said the service"}}, operation)


LATE_COUNTS = [
    ("its success", lambda: scaled(1), {"op": "op-7", "kind": "scale", "outcome": "accepted", "detail": "the service answered with the desired count 1"}),
    ("the service's own refusal", lambda: failure("ecs", "ServiceNotActiveException", "UpdateService"), {"op": "op-7", "kind": "scale", "outcome": "refused", "detail": "ServiceNotActiveException"}),
    ("a throttling", lambda: failure("ecs", "ThrottlingException", "UpdateService"), None),
    ("a success for another count", lambda: scaled(0), None),
    ("a success that names no service", lambda: {}, None),
]


@pytest.mark.parametrize("what, ends, receipt", LATE_COUNTS, ids=[row[0] for row in LATE_COUNTS])
def test_a_task_counts_late_answer_is_kept_as_the_receipt_of_the_operation_it_was_sent_for(cloud, monkeypatch, what, ends, receipt):
    """D1: the request is bound to its operation before its worker starts. What it answers after the world went on is
    classified by the same table; a terminal answer is that operation's receipt, anything else settles nothing."""
    world, _ = cloud
    monkeypatch.setattr(wmod, "CHANGE_SECONDS", 0.05)
    world.reserve, world.remaining, release = 0.0, (lambda: 0.05), threading.Event()

    def slow(**asked):
        if not release.is_set():
            release.wait(5)
        got = ends()
        if isinstance(got, Exception):
            raise got
        return got
    world.ecs = type("Ecs", (), {"update_service": staticmethod(slow)})()
    assert world.scale(1, "op-7") == ("unknown", "no answer within 0.05 s") and world.late() == [] and world.outstanding() == 1
    release.set()
    assert world.settle(2) == 0
    world.remaining = lambda: 5.0                    # a LATER operation gets its own answer, and never the old one's
    later = world.scale(1, "op-8")
    assert later[0] == ("accepted" if what == "its success" else "refused" if receipt else "unknown")
    assert world.late() == ([receipt] if receipt else []) and world.late() == []      # given out once: the caller's from there on


LATE_NAMES = [
    ("its success", lambda: {"ChangeInfo": {"Id": "/change/C9", "Status": "PENDING"}}, {"claim": CLAIM, "outcome": "accepted", "detail": "/change/C9"}),
    ("Route 53's own refusal", lambda: failure("route53", "InvalidChangeBatch", "ChangeResourceRecordSets"), {"claim": CLAIM, "outcome": "refused", "detail": "InvalidChangeBatch"}),
    ("a throttling", lambda: failure("route53", "Throttling", "ChangeResourceRecordSets"), None),
    ("a success without a change id", lambda: {"ChangeInfo": {"Status": "PENDING"}}, None),
]


@pytest.mark.parametrize("what, ends, receipt", LATE_NAMES, ids=[row[0] for row in LATE_NAMES])
def test_a_name_changes_late_answer_is_kept_as_the_receipt_of_the_claim_it_was_sent_for(cloud, monkeypatch, what, ends, receipt):
    world, _ = cloud
    monkeypatch.setattr(wmod, "CHANGE_SECONDS", 0.05)
    world.reserve, world.remaining, release = 0.0, (lambda: 0.05), threading.Event()

    def slow(**asked):
        release.wait(5)
        got = ends()
        if isinstance(got, Exception):
            raise got
        return got
    world.r53 = type("Names", (), {"change_resource_record_sets": staticmethod(slow)})()
    assert world.names.send(BATCH, CLAIM) == ("unknown", "no answer within 0.05 s") and world.late() == []
    release.set()
    for left in list(world.behind):                  # it returns by itself; nobody has asked what is outstanding
        left.thread.join(2)
    assert world.late() == ([receipt] if receipt else []) and world.late() == [] and world.outstanding() == 0


ACCEPTED = {"op": OP, "kind": "scale", "outcome": "accepted", "detail": "the service answered with the desired count 1"}
C9 = type("Names", (), {"change_resource_record_sets": staticmethod(lambda **asked: {"ChangeInfo": {"Id": "/change/C9", "Status": "PENDING"}})})


def test_the_worker_that_gets_a_terminal_answer_gives_its_receipt_to_the_handlers_note_first(cloud):
    """The contract's section 6 (v .8): the worker's own thread gives the terminal receipt to the handler's note before
    the answer is returned; the classifier, the owner's epoch and the request id are bound before the worker starts;
    an answer that is not terminal is not noted."""
    world, stubs = cloud
    noted, world.request = [], "req-9"
    world.note = lambda receipt, epoch, request: noted.append((receipt, epoch, request, threading.current_thread().name)) or True
    stubs["ecs"].add_response("update_service", scaled(1), dict(SCALE, desiredCount=1))
    assert world.scale(1, OP, "e7")[0] == "accepted" and noted == [(ACCEPTED, "e7", "req-9", "owner-world")] and world.behind == []
    stubs["ecs"].add_client_error("update_service", service_error_code="ServiceNotActiveException")
    assert world.scale(1, OP, "e7") == ("refused", "ServiceNotActiveException") and noted[1][0] == dict(ACCEPTED, outcome="refused", detail="ServiceNotActiveException")
    stubs["ecs"].add_client_error("update_service", service_error_code="ThrottlingException")
    assert world.scale(1, OP, "e7")[0] == "unknown" and len(noted) == 2      # not terminal: there is nothing to copy
    world.r53 = C9()
    assert world.names.send(BATCH, CLAIM, "e7") == ("accepted", "/change/C9") and noted[2][:3] == ({"claim": CLAIM, "outcome": "accepted", "detail": "/change/C9"}, "e7", "req-9")

    def later(**asked):
        world.request = "a later invocation's"       # what the world holds changes while the worker runs
        return scaled(1)
    world.ecs, world.request = type("Ecs", (), {"update_service": staticmethod(later)})(), "req-10"
    assert world.scale(1, OP, "e8")[0] == "accepted" and noted[3][1:3] == ("e8", "req-10")      # bound before it started


def test_a_terminal_answer_whose_copy_cannot_be_written_is_not_given_to_its_caller(cloud, monkeypatch):
    """The answer to #607's fix design, A: the handler's note says that the copy is not written. scale() and send()
    then raise Unlogged with the receipt, in place of the answer and past the catches that classify what a service
    said. When the caller has gone on meanwhile, that receipt is what late() gives."""
    world, stubs = cloud
    world.note = lambda receipt, epoch, request: False
    stubs["ecs"].add_response("update_service", scaled(1), dict(SCALE, desiredCount=1))
    with pytest.raises(wmod.Unlogged) as failed:
        world.scale(1, OP)
    assert failed.value.receipt == ACCEPTED and world.behind == [] and world.late() == []
    stubs["ecs"].add_client_error("update_service", service_error_code="ServiceNotActiveException")
    with pytest.raises(wmod.Unlogged) as failed:
        world.scale(1, OP)
    assert failed.value.receipt["outcome"] == "refused"
    stubs["ecs"].add_client_error("update_service", service_error_code="ThrottlingException")
    assert world.scale(1, OP)[0] == "unknown"        # nothing terminal: nothing was to be copied, and nothing is raised
    world.r53 = C9()
    with pytest.raises(wmod.Unlogged) as failed:
        world.names.send(BATCH, CLAIM)
    assert failed.value.receipt == {"claim": CLAIM, "outcome": "accepted", "detail": "/change/C9"}
    monkeypatch.setattr(wmod, "CHANGE_SECONDS", 0.05)
    world.reserve, world.remaining, release = 0.0, (lambda: 0.05), threading.Event()
    world.ecs = type("Ecs", (), {"update_service": staticmethod(lambda **asked: release.wait(5) and scaled(1))})()
    assert world.scale(1, "op-7")[0] == "unknown" and world.alive() and world.late() == []      # the caller went on; the look only looks
    release.set()
    world.behind[0].thread.join(2)
    assert not world.alive() and len(world.behind) == 1      # finished, and not taken yet: the look takes nothing
    assert world.late() == [dict(ACCEPTED, op="op-7")] and world.late() == [] and world.behind == []


def test_a_changing_worker_is_registered_from_before_it_runs_until_its_result_is_taken(monkeypatch):
    """The answer to #607's fix design, C: a worker is in `behind` whatever happens between its start and its end, so
    that the look at what still lives misses none. A result that is taken in time takes it out; a late one leaves it;
    and a wait that is interrupted leaves it too."""
    behind, seen, gate = [], [], threading.Event()
    assert wmod.within(1, lambda: seen.append((len(behind), behind[0].thread is threading.current_thread())) or "x", behind) == "x"
    assert seen == [(1, True)] and behind == []
    with pytest.raises(ValueError):
        wmod.within(1, lambda: int("no"), behind)
    assert behind == []
    with pytest.raises(wmod.Late):
        wmod.within(0.01, lambda: gate.wait(2), behind)
    assert len(behind) == 1 and behind[0].thread.is_alive()
    gate.set()
    behind[0].thread.join(2)
    real, behind, gate = threading.Thread, [], threading.Event()

    class Interrupted(real):
        def join(self, timeout=None):
            raise KeyboardInterrupt()
    monkeypatch.setattr(wmod, "threading", type("Threading", (), {"Thread": Interrupted}))
    with pytest.raises(KeyboardInterrupt):
        wmod.within(1, lambda: gate.wait(2), behind)
    assert len(behind) == 1 and behind[0].thread.is_alive()      # launched, and still known
    gate.set()
    real.join(behind[0].thread, 2)

    class Unstartable(real):
        def start(self):
            raise RuntimeError("can't start new thread")
    behind = []
    monkeypatch.setattr(wmod, "threading", type("Threading", (), {"Thread": Unstartable}))
    with pytest.raises(RuntimeError, match="can't start"):
        wmod.within(1, lambda: "x", behind)
    assert behind == []                              # never started: nothing of it is behind


def test_a_change_is_sent_only_bound_to_the_operation_journalled_for_it(cloud):
    """D1: the identity is fixed before the request. The task count takes its operation from the owner's state as the
    step last wrote it; the name takes its claim from the step's journal, for exactly the batch journalled there."""
    world, stubs = cloud                             # only the two last requests are stubbed: any other would fail the case
    for nobody in (None, "", 7):
        assert world.scale(0, nobody) == ("unsent", "the change is not bound to an operation of the owner")
        assert world.names.send(BATCH, nobody) == ("unsent", "the change is not bound to a claim of the mover")
    env, journalled = world.step(), dict(kind="scale", id=OP, count=0, outcome="dispatching")
    for state in (None, {}, {"open": None}, {"open": {"kind": "gate", "id": OP, "commands": []}}, {"open": dict(journalled, kind="gate")}, {"open": dict(journalled, count=1)},
                  {"open": dict(journalled, outcome="accepted")}, {"open": dict(journalled, outcome="unknown")}, {"open": dict(journalled, id="")}, {"open": dict(journalled, id=None)}):
        env.item.state = state
        assert env.scale(0) == ("unsent", "the owner's state as this step wrote it journals no such change of the task count")
    env.item.state = {"open": journalled}
    stubs["ecs"].add_response("update_service", scaled(0), SCALE)
    assert env.scale(0)[0] == "accepted"
    names, batch = env.item.names, dict(BATCH, Comment=f"REQ-594 origin mover m change 3 claim {CLAIM}")
    assert isinstance(names, wmod.StepNames) and (names.zone, names.name) == (ZONE, NAME)
    claimed = {"claim": CLAIM, "batch": batch, "outcome": "dispatching"}
    for journal in (store.UNKNOWN, (7, None), (7, {"open": None}), (7, {"open": dict(claimed, outcome="unanswered")}), (7, {"open": dict(claimed, outcome="accepted")}),
                    (7, {"open": dict(claimed, batch=dict(batch, Changes=[]))}), (7, {"open": dict(claimed, claim="d" * 32)}), (7, {"open": dict(claimed, claim="")})):
        env.item.journal = journal
        assert names.send(batch) == ("unsent", "the batch is not the one this step journalled for its open claim")
    env.item.journal = (7, {"open": claimed})
    assert names.send("no batch")[0] == "unsent" and names.send(dict(batch, Comment="another marker"))[0] == "unsent"
    stubs["route53"].add_response("change_resource_record_sets", {"ChangeInfo": {"Id": "/change/C7", "Status": "PENDING", "SubmittedAt": WHEN}}, {"HostedZoneId": ZONE, "ChangeBatch": batch})
    assert names.send(batch) == ("accepted", "/change/C7")
    with pytest.raises(AttributeError):
        names.servers


def test_reads_left_behind_are_bounded_in_number(cloud, monkeypatch):
    """D1's last point: repeated late reads must not pile up threads across a container's invocations."""
    world, stubs = cloud
    monkeypatch.setattr(wmod, "READ_SECONDS", 0.02)
    release, begun, real = threading.Event(), [], world.ecs
    world.ecs = type("Slow", (), {"describe_services": lambda self, **asked: begun.append(1) or release.wait(5)})()
    for _ in range(wmod.READS_BEHIND):
        with pytest.raises(owner.Unreadable, match="no answer within 0.02 s"):
            world.service([], RECORD)
    for _ in range(3):
        with pytest.raises(owner.Unreadable, match=f"{wmod.READS_BEHIND} earlier reads of this function have not returned"):
            world.service([], RECORD)
    assert len(begun) == wmod.READS_BEHIND and world.outstanding() == 0       # no further thread was begun; and a read is no change
    assert world.credential() is None and world.names.change_status("/change/C1") is None      # every read is held back by the same bound
    with pytest.raises(mover.Unreadable, match="have not returned"):
        world.names.mark_read()
    with pytest.raises(owner.Unreadable, match="have not returned"):
        world.wanted()
    assert world.ready() == ("unanswered", "not sent: the controller's credential could not be read")
    release.set()
    for left in list(world.idle):
        left.thread.join(2)
    world.ecs = real
    see(stubs)                                       # they have returned: reads are begun again
    assert world.service([TASK], RECORD)["task"] == TASK and world.idle == []


def test_the_one_deadline_of_a_wait_is_fixed_before_its_worker_is_started(monkeypatch):
    """Starting the worker is inside the wait, not before it. With 0.04 s spent on the start
    and 0.05 s allowed, what is waited for afterwards is the 0.01 s that is left, once; and a start that used the whole
    time up leaves nothing to wait for."""
    clock, joins = [10.0], []

    class Worker:
        cost = 0.04

        def __init__(self, **made):
            pass

        def start(self):
            clock[0] += self.cost

        def join(self, seconds):
            joins.append(seconds)
            clock[0] += seconds

        def is_alive(self):
            return True
    monkeypatch.setattr(wmod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(wmod.threading, "Thread", Worker)
    behind = []
    with pytest.raises(wmod.Late, match="no answer within 0.05 s"):
        wmod.within(0.05, lambda: None, behind)
    assert len(joins) == 1 and joins[0] == pytest.approx(0.01) and clock[0] == pytest.approx(10.05) and len(behind) == 1
    Worker.cost = 0.2
    with pytest.raises(wmod.Late):
        wmod.within(0.05, lambda: None, behind)
    assert joins[1:] == [0.0] and len(behind) == 2


# --- what is wanted ---------------------------------------------------------------------------------------------------

def typed(value):
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, (int, float)):
        return {"N": repr(value)}
    if isinstance(value, str):
        return {"S": value}
    if isinstance(value, dict):
        return {"M": {key: typed(inner) for key, inner in value.items()}}
    return {"NULL": True}


def op(kind, seq=4, at=NOW - 30, **more):
    return {"kind": kind, "seq": seq, "at": at, "by": "arn:aws:iam::123456789012:user/igor", "id": "0" * 32, **more}


PROOF = {"epoch": "e1", "gen": 0, "seq": 3, "task": TASK, "start": "s1", "definition": DEFINITION, "address": IP, "name": {"revision": 9, "claim": "c" * 32, "id": "/change/C1"}}
NOTHING = {"wake": 0, "sleep": 0, "route": None}           # the owner's contract 4b, v .17: one typed latest route intent (D3)
NEW = {"epoch": "e1", "gen": 0}                            # a new-form route intent carries the owner's epoch and its generation
WANTED = [
    ("no item at all", None, NOTHING),
    ("a visitor's wake alone", {"wake_pending": 2}, dict(NOTHING, wake=2)),
    ("a sleep within its ten minutes", {"seq": 4, "op": op("sleep", force=False)}, dict(NOTHING, sleep=4)),
    ("a sleep and an older wake that is still pending", {"wake_pending": 1, "seq": 4, "op": op("sleep")}, dict(NOTHING, wake=1, sleep=4)),
    ("a sleep past its ten minutes", {"seq": 4, "op": op("sleep", at=NOW - 601)}, NOTHING),
    ("a sleep at the edge of its ten minutes", {"seq": 4, "op": op("sleep", at=NOW - 600)}, dict(NOTHING, sleep=4)),
    ("a sleep a minute ahead of this clock", {"seq": 4, "op": op("sleep", at=NOW + 60)}, dict(NOTHING, sleep=4)),
    ("a sleep further ahead", {"seq": 4, "op": op("sleep", at=NOW + 61)}, NOTHING),
    ("an operator's wake", {"wake_pending": 3, "seq": 4, "op": op("wake")}, dict(NOTHING, wake=3)),
    ("an old-form back (refused once by the owner, never unreadable)", {"seq": 7, "op": op("back", seq=7, at=NOW - 86400)}, dict(NOTHING, route={"kind": "back", "seq": 7, "old": True})),
    ("an old-form direct", {"seq": 3, "op": op("direct", seq=3)}, dict(NOTHING, route={"kind": "direct", "seq": 3, "old": True})),
    ("an old-form commit, whatever it carries", {"seq": 4, "op": dict(op("commit"), token=PROOF, **{"for": 3})}, dict(NOTHING, route={"kind": "commit", "seq": 4, "old": True})),
    ("a direct", {"seq": 3, "op": op("direct", seq=3, **NEW)}, dict(NOTHING, route={"kind": "direct", "seq": 3, "old": False, **NEW})),
    ("a leave", {"seq": 4, "op": op("leave", **NEW)}, dict(NOTHING, route={"kind": "leave", "seq": 4, "old": False, **NEW})),
    ("a commit with its token", {"seq": 4, "op": dict(op("commit", **NEW), token=PROOF, **{"for": 3})},
     dict(NOTHING, route={"kind": "commit", "seq": 4, "old": False, "for": 3, "token": PROOF, **NEW})),
    ("a back for its leave", {"seq": 7, "op": op("back", seq=7, epoch="e1", gen=1, leave=4)}, dict(NOTHING, route={"kind": "back", "seq": 7, "old": False, "epoch": "e1", "gen": 1, "leave": 4})),
    ("a retry of its leave", {"seq": 8, "op": op("retry", seq=8, epoch="e1", gen=1, leave=4)}, dict(NOTHING, route={"kind": "retry", "seq": 8, "old": False, "epoch": "e1", "gen": 1, "leave": 4})),
]


@pytest.mark.parametrize("what, item, want", WANTED, ids=[row[0] for row in WANTED])
def test_what_is_wanted_is_read_from_the_live_intent_item(cloud, what, item, want):
    world, stubs = cloud
    answer = {} if item is None else {"Item": {"pk": {"S": "intent#live"}, **{key: typed(value) for key, value in item.items()}}}
    stubs["dynamodb"].add_response("get_item", answer, {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "intent#live"}}, "ConsistentRead": True})
    assert world.wanted() == want


def without(token, key):
    return {name: value for name, value in token.items() if name != key}


MALFORMED = [
    ("a kind this owner does not know", {"seq": 4, "op": op("hold", until=NOW + 3600)}),
    ("a forced sleep", {"seq": 4, "op": op("sleep", force=True)}),
    ("a sleep whose force is no boolean", {"seq": 4, "op": op("sleep", force="no")}),
    ("a sequence and no intent", {"seq": 4}),
    ("an intent and no sequence", {"op": op("sleep")}),
    ("an intent beyond the item's sequence", {"seq": 3, "op": op("sleep")}),
    ("an intent older than the item's sequence", {"seq": 9, "op": op("sleep")}),
    ("a sequence that is no whole number, though it equals the item's", {"seq": 4, "op": op("sleep", seq=4.0)}),
    ("a sequence of 0", {"seq": 4, "op": op("back", seq=0)}),
    ("a time that is no number", {"seq": 4, "op": op("sleep", at="now")}),
    ("a commit without its token", {"seq": 4, "op": dict(op("commit", **NEW), **{"for": 3})}),
    ("a commit without the direct it is for", {"seq": 4, "op": dict(op("commit", **NEW), token=PROOF)}),
    ("a commit for a later direct", {"seq": 4, "op": dict(op("commit", **NEW), token=PROOF, **{"for": 4})}),
    ("a token without its task", {"seq": 4, "op": dict(op("commit", **NEW), token=without(PROOF, "task"), **{"for": 3})}),
    ("a token without the name's claim", {"seq": 4, "op": dict(op("commit", **NEW), token=dict(PROOF, name=without(PROOF["name"], "claim")), **{"for": 3})}),
    ("a token without its generation", {"seq": 4, "op": dict(op("commit", **NEW), token=without(PROOF, "gen"), **{"for": 3})}),
    # v .19: a commit for D carries D's own token, of the intent's epoch and generation
    ("a commit for another direct than its token's", {"seq": 4, "op": dict(op("commit", **NEW), token=PROOF, **{"for": 2})}),
    ("a commit whose token is of another epoch", {"seq": 4, "op": dict(op("commit", **NEW), token=dict(PROOF, epoch="e0"), **{"for": 3})}),
    ("a commit whose token is of another generation", {"seq": 4, "op": dict(op("commit", **NEW), token=dict(PROOF, gen=1), **{"for": 3})}),
    ("a new-form intent without its generation", {"seq": 4, "op": op("leave", epoch="e1")}),
    ("a new-form intent whose generation is no whole number", {"seq": 4, "op": op("leave", epoch="e1", gen="1")}),
    ("a retry without the leave it retries", {"seq": 4, "op": op("retry", **NEW)}),
    ("a back whose leave is no sequence", {"seq": 4, "op": op("back", leave="4", **NEW)}),
    ("a pending wake that is no whole number", {"wake_pending": 1.5}),
    ("a pending wake below 0", {"wake_pending": -1}),
    ("an intent that is no mapping", {"seq": 4, "op": "sleep"}),
]


@pytest.mark.parametrize("what, item", MALFORMED, ids=[row[0] for row in MALFORMED])
def test_what_does_not_read_as_wanted_is_unreadable_and_never_zeros(cloud, what, item):
    world, stubs = cloud
    stubs["dynamodb"].add_response("get_item", {"Item": {key: typed(value) for key, value in item.items()}})
    with pytest.raises(owner.Unreadable, match="what is wanted"):
        world.wanted()


def test_a_read_of_what_is_wanted_that_fails_or_holds_another_type_is_unreadable(cloud):
    world, stubs = cloud
    stubs["dynamodb"].add_client_error("get_item", service_error_code="ProvisionedThroughputExceededException")
    with pytest.raises(owner.Unreadable, match=r"what is wanted could not be read \(ProvisionedThroughputExceededException\)"):
        world.wanted()
    stubs["dynamodb"].add_response("get_item", {"Item": {"wake_pending": {"SS": ["1"]}}})
    with pytest.raises(owner.Unreadable, match="did not read as an item"):
        world.wanted()
    assert world.now() == NOW and len(world.new_id()) == 32 and world.new_id() != world.new_id()


# --- the name's side ----------------------------------------------------------------------------------------------------

LISTING = {"HostedZoneId": ZONE, "StartRecordName": NAME, "MaxItems": "100"}
BATCH = {"Comment": "REQ-594 origin mover", "Changes": [{"Action": "CREATE", "ResourceRecordSet": mover.pair(NAME, mover.txt(9, "a" * 32, "live", IP), IP)[0]}]}


def listed(sets, truncated=False):
    return {"ResourceRecordSets": sets, "IsTruncated": truncated, "MaxItems": "100"}


def test_the_names_record_sets_are_one_whole_answer_in_the_form_the_mover_compares(cloud):
    world, stubs = cloud
    names, pair = world.names, mover.pair(NAME, mover.txt(9, "a" * 32, "live", IP), IP)
    after = {"Name": "other.app.testrobin.ai.", "Type": "A", "TTL": 60, "ResourceRecords": [{"Value": "1.2.3.4"}]}
    stubs["route53"].add_response("list_resource_record_sets", listed(pair + [after], truncated=True), LISTING)
    got = names.listing()
    assert got == pair and mover.canonical(NAME, got)["address"] == IP          # only this name's sets, although the answer went past it
    stubs["route53"].add_response("list_resource_record_sets", listed([after]), LISTING)
    assert names.listing() == [] and (names.zone, names.name) == (ZONE, NAME)
    for answer, why in ((listed(pair, truncated=True), "more record sets than one answer"), (listed([after] + pair), "out of order")):
        stubs["route53"].add_response("list_resource_record_sets", answer, LISTING)
        with pytest.raises(mover.Unreadable, match=why):
            names.listing()
    stubs["route53"].add_client_error("list_resource_record_sets", service_error_code="NoSuchHostedZone")
    with pytest.raises(mover.Unreadable, match=r"record sets could not be read \(NoSuchHostedZone\)"):      # the MOVER's Unreadable: its step catches no other
        names.listing()


def test_a_change_of_the_name_is_one_request_and_only_route_53s_own_refusal_says_refused(cloud):
    world, stubs = cloud
    asked = {"HostedZoneId": ZONE, "ChangeBatch": BATCH}
    stubs["route53"].add_response("change_resource_record_sets", {"ChangeInfo": {"Id": "/change/C0123456789ABC", "Status": "PENDING", "SubmittedAt": WHEN}}, asked)
    assert world.names.send(BATCH, CLAIM) == ("accepted", "/change/C0123456789ABC")
    stubs["route53"].add_response("change_resource_record_sets", {"ChangeInfo": {"Id": "not an id", "Status": "PENDING", "SubmittedAt": WHEN}}, asked)
    assert world.names.send(BATCH, CLAIM) == ("unknown", "an answer without a change id")
    for code in wmod.NAME_REFUSED:
        stubs["route53"].add_client_error("change_resource_record_sets", service_error_code=code, expected_params=asked)
        assert world.names.send(BATCH, CLAIM) == ("refused", code)
    for code in ("Throttling", "ServiceUnavailable", "InternalError"):
        stubs["route53"].add_client_error("change_resource_record_sets", service_error_code=code)
        assert world.names.send(BATCH, CLAIM) == ("unknown", code)


def test_a_changes_status_and_the_hand_overs_mark(cloud):
    world, stubs = cloud
    for status, said in (("INSYNC", "INSYNC"), ("PENDING", "PENDING")):
        stubs["route53"].add_response("get_change", {"ChangeInfo": {"Id": "/change/C1", "Status": status, "SubmittedAt": WHEN}}, {"Id": "/change/C1"})
        assert world.names.change_status("/change/C1") == said
    stubs["route53"].add_client_error("get_change", service_error_code="NoSuchChange")
    assert world.names.change_status("/change/C1") is None
    stubs["route53"].add_response("get_change", {"ChangeInfo": {"Id": "/change/C1", "Status": "DONE", "SubmittedAt": WHEN}})
    assert world.names.change_status("/change/C1") is None        # only the two states Route 53 documents are states
    stubs["route53"].add_response("get_change", {"ChangeInfo": {"Id": "/change/C2", "Status": "INSYNC", "SubmittedAt": WHEN}})
    assert world.names.change_status("/change/C1") is None        # another change's status proves nothing
    stubs["route53"].add_response("get_change", {"ChangeInfo": {"Id": "C1", "Status": "INSYNC", "SubmittedAt": WHEN}})
    assert world.names.change_status("/change/C1") == "INSYNC"    # the same change, named without its prefix
    stubs["ssm"].add_response("get_parameter", {"Parameter": {"Name": MARK, "Value": "a" * 32}}, {"Name": MARK})
    assert world.names.mark_read() == "a" * 32
    stubs["ssm"].add_client_error("get_parameter", service_error_code="ParameterNotFound")
    assert world.names.mark_read() is None
    stubs["ssm"].add_client_error("get_parameter", service_error_code="AccessDeniedException")
    with pytest.raises(mover.Unreadable, match=r"mark could not be read \(AccessDeniedException\)"):
        world.names.mark_read()
    stubs["ssm"].add_response("get_parameter", {"Parameter": {"Name": MARK}})
    with pytest.raises(mover.Unreadable, match="did not read as a value"):
        world.names.mark_read()
    assert mover.ID.fullmatch(world.names.new_id()) and world.names.now() == "2027-01-15T08:00:00Z"


def test_the_constants_this_module_repeats_are_those_of_their_owners():
    origin, setup = load("origin", AWS), load("setup_origin_name", AWS)
    assert wmod.NAME_REFUSED == origin.REFUSED and wmod.CHANGE_ID.pattern == setup.CHANGE_ID.pattern
    assert (NAME, MARK) == (setup.NAME, setup.MARK) and wmod.INTENT_KEY == {"pk": {"S": "intent#live"}}
    control = (AWS.parents[1] / "backend" / "control.py").read_text()
    assert f"BODY_LIMIT = {wmod.COMMAND_LIMIT}\n" in control and f'HEADER = b"{wmod.CONTROL_HEADER.lower()}"\n' in control
