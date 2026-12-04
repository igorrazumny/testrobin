"""REQ-594 step 6 part 4 (b), b2.3b: make owner ARGS=--activate (TC-REQ-594-85; the adapter's contract, section 9,
v .16). The command runs against boto3's real clients under botocore's Stubber, so the requests it sends and the
answers it reads have the services' own shapes; the deployed package is served by a fetch of the test's own."""
import base64
import hashlib
import importlib.util
import io
import json
import zipfile
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("owner_cli_for_activate", ROOT / "deploy" / "aws" / "owner_cli.py")
cli = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cli)

NO_KEYS = {"aws_access_key_id": "none", "aws_secret_access_key": "none"}      # placeholders: the Stubber answers, nothing is sent
ACCOUNT, ZONE_ID = "123456789012", "Z0123456789ABCDEFGHIJ"
WANT = cli.expected(ACCOUNT, ZONE_ID)
FN, RULE = WANT["FunctionArn"], WANT["rule"]
LOCATION = "https://awslambda-us-east-2-tasks.s3.us-east-2.amazonaws.com/snapshots/123456789012/testrobin-owner-abc?X-Amz-Signature=secretish"


def client(name):
    return boto3.client(name, region_name="us-east-2", **NO_KEYS)


def zipped(entries, when=(2026, 12, 4, 12, 0, 0), method=zipfile.ZIP_DEFLATED):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", method) as archive:
        for name, data in entries:
            archive.writestr(zipfile.ZipInfo(name, when), data)
    return buffer.getvalue()


def checkout(**changed):
    """The five modules of this checkout, as (name, bytes), with any of them replaced or left out (None)."""
    rows = [(name, changed.get(name, (cli.LIFE / name).read_bytes())) for name in cli.MODULES]
    return [(name, data) for name, data in rows if data is not None]


def sha(raw):
    return base64.b64encode(hashlib.sha256(raw).digest()).decode()


PACKAGE = zipped(checkout())


def configuration(**more):
    conf = {key: value for key, value in WANT.items() if key != "rule"}
    conf.update(CodeSha256=sha(PACKAGE), CodeSize=len(PACKAGE), LoggingConfig={"LogFormat": "Text", "LogGroup": "/aws/lambda/testrobin-owner"})
    conf.update(more)
    return {key: value for key, value in conf.items() if value is not None}


POLICY = {"Version": "2012-10-17", "Id": "default", "Statement": [
    {"Sid": "testrobin-owner-schedule", "Effect": "Allow", "Principal": {"Service": "events.amazonaws.com"}, "Action": "lambda:InvokeFunction",
     "Resource": FN, "Condition": {"ArnLike": {"AWS:SourceArn": RULE}}}]}


def setup(conf=None, reserved=1, tries=None, rule=None, targets=None, policy=None, failing=None):
    """The clients of a setup read: each answer as given, the one in `failing` (an operation's name) refused."""
    lam, events = client("lambda"), client("events")
    stubs = Stubber(lam), Stubber(events)
    answers = [
        (stubs[0], "get_function", {"Configuration": configuration() if conf is None else conf, "Code": {"RepositoryType": "S3", "Location": LOCATION}}, {"FunctionName": "testrobin-owner"}),
        (stubs[0], "get_function_concurrency", {"ReservedConcurrentExecutions": reserved} if reserved is not None else {}, {"FunctionName": "testrobin-owner"}),
        (stubs[0], "get_function_event_invoke_config", tries if tries is not None else {"FunctionArn": FN, "MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 60,
                                                                                         "DestinationConfig": {"OnSuccess": {}, "OnFailure": {}}}, {"FunctionName": "testrobin-owner"}),
        (stubs[1], "describe_rule", rule if rule is not None else {"Name": "testrobin-owner", "Arn": RULE, "ScheduleExpression": "rate(1 minute)", "State": "ENABLED",
                                                                   "EventBusName": "default"}, {"Name": "testrobin-owner"}),
        (stubs[1], "list_targets_by_rule", {"Targets": targets if targets is not None else [{"Id": "1", "Arn": FN}]}, {"Rule": "testrobin-owner"}),
        (stubs[0], "get_policy", {"Policy": json.dumps(POLICY if policy is None else policy), "RevisionId": "r-1"}, {"FunctionName": "testrobin-owner"}),
    ]
    for stub, operation, answer, params in answers:
        if operation == failing:
            stub.add_client_error(operation, service_error_code="ServiceException", http_status_code=500, expected_params=params)
            break
        stub.add_response(operation, answer, params)
    for stub in stubs:
        stub.activate()
    return {"lambda": lam, "events": events}


def served(raw=PACKAGE):
    seen = []

    def fetch(location):
        seen.append(location)
        return raw
    fetch.seen = seen
    return fetch


def test_the_ready_setup_passes_and_its_package_is_compared_entry_by_entry(capsys):
    fetch = served()
    assert cli.ready_setup(setup(), WANT, fetch) is None
    assert fetch.seen == [LOCATION] and capsys.readouterr().out == ""      # the code's address is never printed


def test_equal_contents_in_a_zip_of_other_metadata_pass_by_the_hash_the_function_names():
    other = zipped(list(reversed(checkout())), when=(1999, 1, 1, 0, 0, 0), method=zipfile.ZIP_STORED)
    assert other != PACKAGE
    assert cli.ready_setup(setup(configuration(CodeSha256=sha(other))), WANT, served(other)) is None


def duplicated():
    """A zip that holds owner.py twice (zipfile warns when it writes a name again; that is the point here)."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return zipped(checkout() + [("owner.py", (cli.LIFE / "owner.py").read_bytes())])


@pytest.mark.parametrize("raw, said", [
    (zipped(checkout(**{"owner.py": b"# another owner\n"})), "the package's owner.py is not this checkout's"),
    (zipped(checkout() + [("extra.py", b"pass\n")]), "not exactly the five modules"),
    (zipped(checkout(**{"origin_mover.py": None})), "not exactly the five modules"),
    (duplicated(), "the package holds an entry twice"),
    (b"not a zip at all", "the package does not read as a zip"),
])
def test_a_package_that_is_not_exactly_this_checkouts_five_modules_is_refused(raw, said):
    with pytest.raises(cli.Refused, match=said):
        cli.ready_setup(setup(configuration(CodeSha256=sha(raw))), WANT, served(raw))


def test_a_package_whose_hash_is_not_the_functions_is_refused():
    with pytest.raises(cli.Refused, match="not the one the function names by its hash"):
        cli.ready_setup(setup(configuration(CodeSha256=sha(b"another package"))), WANT, served())


def test_a_download_that_fails_or_is_too_long_is_refused_and_its_address_is_never_said():
    def broken(location):
        raise OSError("connection reset for " + location)
    with pytest.raises(cli.Refused, match=r"could not be downloaded \(OSError\)") as refused:
        cli.ready_setup(setup(), WANT, broken)
    assert "X-Amz-Signature" not in str(refused.value) and "awslambda" not in str(refused.value)
    with pytest.raises(cli.Refused, match="longer than"):
        cli.ready_setup(setup(), WANT, served(None))


def test_download_refuses_an_address_that_is_not_https():
    with pytest.raises(ValueError):
        cli.download("http://example.com/package.zip")


@pytest.mark.parametrize("more, said", [
    ({"Runtime": "python3.12"}, "Runtime"), ({"Handler": "other.handler"}, "Handler"), ({"Role": f"arn:aws:iam::{ACCOUNT}:role/other"}, "Role"),
    ({"Timeout": 900}, "Timeout"), ({"MemorySize": 128}, "MemorySize"), ({"Architectures": ["x86_64"]}, "Architectures"),
    ({"State": "Pending"}, "State"), ({"LastUpdateStatus": "InProgress"}, "LastUpdateStatus"), ({"FunctionArn": FN + ":7"}, "FunctionArn"),
    ({"Environment": {"Variables": dict(WANT["Environment"]["Variables"], APP_URL="https://elsewhere.example")}}, "environment"),
    ({"Environment": {"Variables": WANT["Environment"]["Variables"], "Error": {"ErrorCode": "KMSAccessDenied", "Message": "x"}}}, "environment"),
    ({"LoggingConfig": {"LogFormat": "JSON", "LogGroup": "/aws/lambda/testrobin-owner"}}, "its log"),
    ({"LoggingConfig": {"LogFormat": "Text", "LogGroup": "/elsewhere"}}, "its log"),
    ({"Layers": [{"Arn": f"arn:aws:lambda:us-east-2:{ACCOUNT}:layer:x:1", "CodeSize": 10}]}, "layers"),
    ({"VpcConfig": {"SubnetIds": ["subnet-1"], "SecurityGroupIds": [], "VpcId": "vpc-1"}}, "VPC"),
])
def test_a_function_configured_otherwise_than_make_setup_owner_leaves_it_is_refused(more, said):
    with pytest.raises(cli.Refused, match=said):
        cli.ready_setup(setup(configuration(**more)), WANT, served())


def test_the_empty_vpc_form_is_accepted():
    empty = {"SubnetIds": [], "SecurityGroupIds": [], "VpcId": "", "Ipv6AllowedForDualStack": False}
    assert cli.ready_setup(setup(configuration(VpcConfig=empty)), WANT, served()) is None


@pytest.mark.parametrize("kwargs, said", [
    ({"reserved": 2}, "reservation reads 2"), ({"reserved": None}, "reservation reads None"),
    ({"tries": {"FunctionArn": FN, "MaximumRetryAttempts": 2, "MaximumEventAgeInSeconds": 60}}, "asynchronous"),
    ({"tries": {"FunctionArn": FN, "MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 3600}}, "asynchronous"),
    ({"tries": {"FunctionArn": FN, "MaximumRetryAttempts": 0, "MaximumEventAgeInSeconds": 60,
                "DestinationConfig": {"OnFailure": {"Destination": f"arn:aws:sqs:us-east-2:{ACCOUNT}:q"}}}}, "asynchronous"),
    ({"rule": {"Name": "testrobin-owner", "Arn": RULE, "ScheduleExpression": "rate(1 minute)", "State": "DISABLED"}}, "schedule is not"),
    ({"rule": {"Name": "testrobin-owner", "Arn": RULE, "ScheduleExpression": "rate(5 minutes)", "State": "ENABLED"}}, "schedule is not"),
    ({"rule": {"Name": "testrobin-owner", "Arn": RULE, "ScheduleExpression": "rate(1 minute)", "State": "ENABLED", "EventPattern": "{}"}}, "schedule is not"),
    ({"targets": [{"Id": "1", "Arn": FN}, {"Id": "2", "Arn": f"arn:aws:lambda:us-east-2:{ACCOUNT}:function:other"}]}, "targets"),
    ({"targets": [{"Id": "9", "Arn": FN}]}, "targets"), ({"targets": [{"Id": "1", "Arn": RULE}]}, "targets"),
    ({"policy": dict(POLICY, Statement=POLICY["Statement"] * 2)}, "one permission"),
    ({"policy": dict(POLICY, Statement=[dict(POLICY["Statement"][0], Condition={"ArnLike": {"AWS:SourceArn": RULE + "-other"}})])}, "one permission"),
])
def test_a_reservation_asynchronous_settings_or_schedule_otherwise_is_refused(kwargs, said):
    with pytest.raises(cli.Refused, match=said):
        cli.ready_setup(setup(**kwargs), WANT, served())


def test_every_way_the_setup_differs_is_said_at_once():
    with pytest.raises(cli.Refused) as refused:
        cli.ready_setup(setup(configuration(Timeout=60), reserved=0, targets=[{"Id": "2", "Arn": FN}]), WANT, served(b"junk"))
    said = str(refused.value)
    assert "Timeout" in said and "hash" in said and "reservation reads 0" in said and "targets" in said


@pytest.mark.parametrize("operation", ["get_function", "get_function_concurrency", "get_function_event_invoke_config", "describe_rule", "list_targets_by_rule", "get_policy"])
def test_a_read_of_the_setup_that_fails_is_refused_with_the_services_code(operation):
    with pytest.raises(cli.Refused, match=r"could not be read \(ServiceException\)"):
        cli.ready_setup(setup(failing=operation), WANT, served())


def zones(*rows, truncated=False):
    sts, r53 = client("sts"), client("route53")
    a, b = Stubber(sts), Stubber(r53)
    a.add_response("get_caller_identity", {"UserId": "AID", "Account": ACCOUNT, "Arn": f"arn:aws:iam::{ACCOUNT}:user/igor"}, {})
    b.add_response("list_hosted_zones", {"HostedZones": [{"Id": f"/hostedzone/{zid}", "Name": name, "CallerReference": "r", "Config": {"PrivateZone": private}}
                                                         for zid, name, private in rows], "Marker": "", "IsTruncated": truncated, "MaxItems": "100"}, {})
    a.activate(), b.activate()
    return {"sts": sts, "route53": r53}


def test_the_account_and_the_one_public_zone_are_read_whole():
    assert cli.identity(zones((ZONE_ID, "testrobin.ai.", False), ("ZOTHER", "other.ai.", False))) == (ACCOUNT, ZONE_ID)


@pytest.mark.parametrize("rows, truncated", [
    ([(ZONE_ID, "testrobin.ai.", False), ("Z2", "testrobin.ai.", False)], False), ([(ZONE_ID, "testrobin.ai.", True)], False), ([], False),
    ([(ZONE_ID, "testrobin.ai.", False)], True)])
def test_two_zones_a_private_zone_none_or_a_cut_list_is_refused(rows, truncated):
    with pytest.raises(cli.Refused):
        cli.identity(zones(*rows, truncated=truncated))


def test_download_reads_through_the_reviewed_reader_within_its_bound(monkeypatch):
    world, seen = cli.load("owner_world"), []

    class Answer:
        def __init__(self, raw):
            self.raw = raw

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, limit):
            seen.append(limit)
            return self.raw[:limit]

    class Reader:
        def __init__(self, raw):
            self.raw = raw

        def open(self, request, timeout):
            seen.append((request.full_url, request.get_header("User-agent"), timeout))
            return Answer(self.raw)
    monkeypatch.setattr(world, "opener", lambda: Reader(b"x" * 10))
    assert cli.download("https://a.example/p.zip") == b"x" * 10
    assert seen == [("https://a.example/p.zip", world.USER_AGENT, world.HTTP_TIMEOUT), cli.PACKAGE_BYTES + 1]
    monkeypatch.setattr(world, "opener", lambda: Reader(b"x" * (cli.PACKAGE_BYTES + 1)))
    assert cli.download("https://a.example/p.zip") is None
