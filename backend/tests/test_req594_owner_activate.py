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
    ({"VpcConfig": {"SubnetIds": [], "SecurityGroupIds": [], "VpcId": "", "Ipv6AllowedForDualStack": True}}, "VPC"),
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
    given = object()                                  # the download verifies with this command's own TLS context (v .20)
    monkeypatch.setattr(cli, "tls", lambda: given)
    monkeypatch.setattr(world, "opener", lambda context: Reader(b"x" * 10) if context is given else None)
    assert cli.download("https://a.example/p.zip") == b"x" * 10
    assert seen == [("https://a.example/p.zip", world.USER_AGENT, world.HTTP_TIMEOUT), cli.PACKAGE_BYTES + 1]
    monkeypatch.setattr(world, "opener", lambda context: Reader(b"x" * (cli.PACKAGE_BYTES + 1)) if context is given else None)
    assert cli.download("https://a.example/p.zip") is None


# --- the operator's TLS (section 9, v .21: the bootstrap deploy's live run met a Python without any root) ----

def material(folder, name):
    """(a root's file, a directory holding that root under its subject hash, a server context with a localhost leaf)."""
    import datetime
    import ssl
    import subprocess
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    folder.mkdir()
    at, key, leaf_key = datetime.datetime.now(datetime.timezone.utc), ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    who = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    root = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(at - datetime.timedelta(days=1)).not_valid_after(at + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False).sign(key, hashes.SHA256()))
    leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])).issuer_name(who)
            .public_key(leaf_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(at - datetime.timedelta(days=1)).not_valid_after(at + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False).sign(key, hashes.SHA256()))
    root_file, leaf_file, key_file = folder / "root.pem", folder / "leaf.pem", folder / "leaf.key"
    root_file.write_bytes(root.public_bytes(serialization.Encoding.PEM))
    leaf_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(leaf_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    hashed = subprocess.check_output(["/usr/bin/openssl", "x509", "-subject_hash", "-noout", "-in", str(root_file)], text=True).strip()
    directory = folder / "capath"
    directory.mkdir()
    (directory / f"{hashed}.0").write_bytes(root_file.read_bytes())
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(str(leaf_file), str(key_file))
    return {"root": root_file, "leaf": leaf_file, "dir": directory, "server": server}


def shake(context, server, hostname="localhost"):
    """One real TLS handshake in memory: raises what the client's verification raises."""
    import ssl
    to_server, to_client, from_server, from_client = (ssl.MemoryBIO() for _ in range(4))
    client = context.wrap_bio(to_client, from_client, server_hostname=hostname)
    side = server.wrap_bio(to_server, from_server, server_side=True)
    done = [False, False]
    for _ in range(50):
        for i, end in enumerate((client, side)):
            if not done[i]:
                try:
                    end.do_handshake()
                    done[i] = True
                except ssl.SSLWantReadError:
                    pass
            if from_client.pending:
                to_server.write(from_client.read())
            if from_server.pending:
                to_client.write(from_server.read())
        if all(done):
            return
    raise AssertionError("the handshake did not complete")


@pytest.fixture
def roots_ab(tmp_path):
    return material(tmp_path / "a", "test root A"), material(tmp_path / "b", "test root B")


def trust(monkeypatch, tmp_path, file=None, directory=None):
    """Python's default trust as OpenSSL resolves it: a default CA file and directory, or none."""
    monkeypatch.setenv("SSL_CERT_FILE", str(file or tmp_path / "no-default-file"))
    monkeypatch.setenv("SSL_CERT_DIR", str(directory or tmp_path / "no-default-dir"))


def test_a_default_directory_is_kept_as_it_is_although_nothing_is_loaded_yet(monkeypatch, tmp_path, roots_ab):
    import ssl
    a, b = roots_ab
    trust(monkeypatch, tmp_path, directory=a["dir"])
    monkeypatch.setattr(cli, "SYSTEM_ROOTS", str(b["root"]))            # another root in the bundle: never added
    context = cli.tls()
    assert context.cert_store_stats()["x509_ca"] == 0                    # read only when used
    shake(context, a["server"])
    with pytest.raises(ssl.SSLCertVerificationError):
        shake(cli.tls(), b["server"])
    monkeypatch.setattr(cli, "SYSTEM_ROOTS", str(tmp_path / "missing.pem"))
    shake(cli.tls(), a["server"])                                        # a missing bundle does not refuse a working default


def test_a_default_file_is_kept_and_the_bundle_never_read(monkeypatch, tmp_path, roots_ab):
    import ssl
    a, b = roots_ab
    trust(monkeypatch, tmp_path, file=a["root"])
    monkeypatch.setattr(cli, "SYSTEM_ROOTS", str(b["root"]))
    shake(cli.tls(), a["server"])
    with pytest.raises(ssl.SSLCertVerificationError):
        shake(cli.tls(), b["server"])                                    # the bundle's root was not added
    monkeypatch.setattr(cli, "SYSTEM_ROOTS", str(tmp_path / "missing.pem"))
    assert cli.tls().cert_store_stats()["x509_ca"] == 1                  # nor read: a missing bundle changes nothing
    empty = tmp_path / "empty-default.pem"
    empty.write_bytes(b"")
    trust(monkeypatch, tmp_path, file=empty)                             # a default that resolves but holds nothing is kept
    with pytest.raises(ssl.SSLCertVerificationError):
        shake(cli.tls(), a["server"])


def test_with_no_default_trust_the_bundle_alone_verifies_with_name_and_chain(monkeypatch, tmp_path, roots_ab):
    import ssl
    a, b = roots_ab
    trust(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "SYSTEM_ROOTS", str(a["root"]))
    context = cli.tls()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname and context.cert_store_stats()["x509_ca"] == 1
    shake(context, a["server"])
    with pytest.raises(ssl.SSLCertVerificationError):
        shake(cli.tls(), b["server"])                                    # another root
    with pytest.raises(ssl.SSLCertVerificationError):
        shake(cli.tls(), a["server"], "wrong.example")                   # another name


@pytest.mark.parametrize("bundle, said", [(None, "gave none (FileNotFoundError)"), (b"", "gave none (SSLError)"),
                                          (b"no certificate here\n", "gave none (SSLError)"), ("leaf", "nor does")])
def test_with_no_default_trust_and_no_root_in_the_bundle_it_refuses(monkeypatch, tmp_path, roots_ab, bundle, said):
    a, _ = roots_ab
    trust(monkeypatch, tmp_path)
    path = a["leaf"] if bundle == "leaf" else tmp_path / "roots.pem"
    if isinstance(bundle, bytes):
        path.write_bytes(bundle)
    monkeypatch.setattr(cli, "SYSTEM_ROOTS", str(path))
    with pytest.raises(cli.Refused, match="this machine's Python holds no root certificate") as refused:
        cli.tls()
    assert said in str(refused.value)


def test_activations_world_reads_the_app_with_this_commands_tls(monkeypatch):
    world, given, made = cli.load("owner_world"), object(), []

    class Opener:
        def open(self, request, timeout):
            return None
    opener = Opener()
    monkeypatch.setattr(cli, "tls", lambda: given)
    monkeypatch.setattr(world, "opener", lambda context=None: made.append(context) or opener)
    clients = dict.fromkeys(("ecs", "ec2", "dynamodb", "ssm", "route53"))
    built = cli.activation_world(clients, ACCOUNT, ZONE_ID)
    assert made == [given] and built.open == opener.open


def test_a_refusal_of_the_tls_is_the_gate_readers_refusal(monkeypatch):
    def refused():
        raise cli.Refused("this machine's Python holds no root certificate, nor does /etc/ssl/cert.pem")
    monkeypatch.setattr(cli, "tls", refused)
    with pytest.raises(cli.Refused, match="holds no root certificate"):
        cli.activation_world(dict.fromkeys(("ecs", "ec2", "dynamodb", "ssm", "route53")), ACCOUNT, ZONE_ID)


# --- part 2: one pass, and the two passes' agreement (section 9: the service, the gate, the journal, the intents) ---

MOVER = cli.load("origin_mover")
TASK = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/0123456789abcdef0123456789abcdef"
DEFN = "arn:aws:ecs:us-east-2:123456789012:task-definition/testrobin:66"
ADDRESS, NAME, HANDED, CLAIM, CHANGE = "3.15.1.2", "origin.app.testrobin.ai.", "a" * 32, "c" * 32, "/change/C0123ABC"
TXT = MOVER.txt(5, HANDED, "live", ADDRESS)
PUBLISHED = {"txt": TXT, "rev": 5, "owner": HANDED, "mode": "live", "address": ADDRESS, "id": CHANGE, "claim": CLAIM, "confirmed": "insync"}
JOURNAL = {"handover": {"zone": ZONE_ID, "name": NAME, "id": HANDED, "setup": '"v=1 rev=0 owner=setup-0123456789abcdef mode=parked target=none"',
                        "at": "2026-12-01T13:32:00Z"}, "owner": HANDED, "seq": 4, "rev": 5, "open": None, "done": [], "published": PUBLISHED}
SNAP = {"task": TASK, "definition": DEFN, "address": ADDRESS, "listed": [TASK], "running": 1, "pending": 0, "desired": 1, "selected": DEFN,
        "closed_at_start": True, "restartable": False, "unadoptable": None, "stopped": []}
WORK = {"admission_held": False, "browser_reserved": False, "run_tasks": 0}
GATE = {"admission": "closed", "seq": None, "error": None, "task": TASK, "start": "s-1", "work": WORK, "busy": False}


class Names:
    zone, name = ZONE_ID, NAME

    def __init__(self, status="INSYNC", sets=None):
        self.status, self.sets = status, MOVER.pair(NAME, TXT, ADDRESS) if sets is None else sets

    def change_status(self, change):
        assert change == CHANGE
        return self.status

    def listing(self):
        return self.sets


class World:
    """The function's World as one pass asks it: the service's snapshot, the app's quiescence answer, the name's side."""

    def __init__(self, snaps=None, gates=None, names=None):
        self.snaps, self.gates, self.names = list(snaps or [SNAP]), list(gates or [("answered", 200, {"quiescent": False, "gate": GATE})]), names or Names()

    def service(self, asked, record):
        assert asked == [] and record == {"definition": DEFN, "image": "x@sha256:" + "0" * 64, "at": "2026-12-04T20:00:00Z"}
        snap = self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]
        if isinstance(snap, Exception):
            raise snap
        return snap

    def ask(self, method, path):
        assert (method, path) == ("GET", "/_control/quiescence")
        return self.gates.pop(0) if len(self.gates) > 1 else self.gates[0]


DEPLOY = {"definition": DEFN, "image": "x@sha256:" + "0" * 64, "at": "2026-12-04T20:00:00Z"}
DEPLOY_CLAIM = {"at": "2026-12-05T02:00:00Z", "attempt": None, "id": "c" * 32, "outcome": None, "phase": "claimed", "target": None}      # b2.4's claim
CLAIMED = {"deploy_claim": {"S": json.dumps(DEPLOY_CLAIM, sort_keys=True)}}


def item(journal=JOURNAL, version=12, **more):
    found = {"pk": {"S": "app"}, "deploy": {"S": json.dumps(DEPLOY)}}
    if journal is not None:
        found.update(origin_journal={"S": json.dumps(journal)}, origin_version={"N": str(version)})
    found.update(more)
    return found


def table(*answers):
    """A DynamoDB client that answers the item and intent#live in turn: each answer an Item (or None for no item)."""
    ddb = client("dynamodb")
    stub = Stubber(ddb)
    for key, found in answers:
        stub.add_response("get_item", {"Item": found} if found is not None else {}, {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": key}}, "ConsistentRead": True})
    stub.activate()
    return {"dynamodb": ddb}


def passed(app=None, intent=None, world=None, now=2000.0):
    return cli.one_pass(table(("app", item() if app is None else app), ("intent#live", intent)), world or World(), now)


def test_one_pass_binds_the_task_its_start_the_gates_raw_sequence_the_journal_and_the_cutoff():
    got = passed()
    assert (got["task"], got["definition"], got["address"], got["start"], got["seq"], got["version"]) == (TASK, DEFN, ADDRESS, "s-1", None, 12)
    assert got["published"] == {"rev": 5, "address": ADDRESS, "id": CHANGE, "claim": CLAIM} and (got["cutoff"], got["wake"]) == (0, 0)


@pytest.mark.parametrize("seq", [0, 41])
def test_a_gate_that_applied_commands_gives_its_raw_sequence(seq):
    assert passed(world=World(gates=[("answered", 200, {"gate": dict(GATE, seq=seq)})]))["seq"] == seq


@pytest.mark.parametrize("gate, said", [
    ({k: v for k, v in GATE.items() if k != "seq"}, "sequence is missing"), (dict(GATE, seq=True), "sequence"), (dict(GATE, seq=-1), "sequence"),
    (dict(GATE, seq="3"), "sequence"), (dict(GATE, task=TASK.replace("0123", "9999")), "not the service's one task"), (dict(GATE, start=""), "no start id"),
    (dict(GATE, admission="open"), "admission is not closed"), (dict(GATE, error="ADMISSION_AT_START is not closed or open"), "configuration error"),
    (dict(GATE, work={"admission_held": False, "browser_reserved": False}), "shape"), (dict(GATE, work=dict(WORK, run_tasks=True)), "shape"),
    (dict(GATE, work=dict(WORK, run_tasks=2)), "shape"), (dict(GATE, work=dict(WORK, run_tasks=2), busy=True, seq=None), None),
])
def test_a_gate_that_is_not_the_closed_gate_of_that_task_is_refused(gate, said):
    world = World(gates=[("answered", 200, {"gate": gate})])
    if said is None:                                   # busy is no reason to refuse: admission closed is not "quiescent"
        assert passed(world=world)["seq"] is None
    else:
        with pytest.raises(cli.Refused, match=said):
            passed(world=world)


@pytest.mark.parametrize("answer, said", [(("unanswered", "Late"), r"could not be read \(Late\)"), (("answered", 403, {"detail": "no"}), "status 403"),
                                          (("answered", 200, {"quiescent": True}), "carries no gate")])
def test_a_gate_that_cannot_be_read_is_refused(answer, said):
    with pytest.raises(cli.Refused, match=said):
        passed(world=World(gates=[answer]))


@pytest.mark.parametrize("snap, said", [
    (dict(SNAP, desired=2), "desired 2"), (dict(SNAP, running=2, listed=[TASK, TASK + "2"]), "between tasks"), (dict(SNAP, pending=1), "between tasks"),
    (dict(SNAP, task=None, definition=None, address=None), "between tasks"), (dict(SNAP, selected=DEFN.replace(":66", ":67")), "replacement"),
    (dict(SNAP, unadoptable="no deploy has recorded what it registered"), "not the reviewed launch"), (dict(SNAP, closed_at_start=False), "admission closed"),
    (dict(SNAP, restartable=True), "restart"), (dict(SNAP, address=None), "no public address"),
])
def test_a_service_that_is_not_settled_on_one_adoptable_task_is_refused(snap, said):
    with pytest.raises(cli.Refused, match=said):
        passed(world=World(snaps=[snap]))


def test_a_service_that_cannot_be_read_is_refused():
    with pytest.raises(cli.Refused, match="the service: the service did not read"):
        passed(world=World(snaps=[cli.load("owner").Unreadable("the service did not read as the one ACTIVE service of the settings")]))


@pytest.mark.parametrize("journal, names, said", [
    (dict(JOURNAL, handover=dict(JOURNAL["handover"], zone="ZOTHER")), None, "not the mover's whole journal"),
    (dict(JOURNAL, open={"claim": "d" * 32, "outcome": "dispatching", "id": None, "seq": 5}), None, "a change of the name is open"),
    (dict(JOURNAL, published=dict(PUBLISHED, mode="parked", address=None, txt=MOVER.txt(5, HANDED, "parked", None))), None, "not published live"),
    (dict(JOURNAL, published=dict(PUBLISHED, address="3.15.1.9", txt=MOVER.txt(5, HANDED, "live", "3.15.1.9"))), None, "not published live"),
    (dict(JOURNAL, published={k: v for k, v in PUBLISHED.items() if k not in ("id", "claim")}), None, "no recorded change id and claim"),
    (JOURNAL, Names(status="PENDING"), "does not read INSYNC"), (JOURNAL, Names(status=None), "does not read INSYNC"),
    (JOURNAL, Names(sets=MOVER.pair(NAME, MOVER.txt(5, HANDED, "live", "3.15.1.9"), "3.15.1.9")), "not the published pair"),
    (JOURNAL, Names(sets=MOVER.pair(NAME, TXT, ADDRESS) + [{"Name": NAME, "Type": "AAAA", "TTL": 60, "ResourceRecords": [{"Value": "::1"}]}]), "record sets"),
])
def test_a_journal_that_is_not_the_published_hand_over_activation_takes_is_refused(journal, names, said):
    with pytest.raises(cli.Refused, match=said):
        passed(app=item(journal), world=World(names=names))


@pytest.mark.parametrize("app, said", [
    (item(owner={"S": json.dumps({"epoch": "e" * 32})}, owner_version={"N": "1"}, origin_journal={"S": json.dumps(dict(JOURNAL, active={"epoch": "e" * 32}))}),
     "holds an owner"),
    (item(origin_journal={"S": json.dumps(dict(JOURNAL, active={"epoch": "e" * 32}))}), "do not name one activation"),
    (item(journal=None), "never handed over"), (item(origin_version={"N": "x"}), "does not read as a value"),
])
def test_an_item_with_an_owner_a_marker_alone_or_no_journal_is_refused(app, said):
    with pytest.raises(cli.Refused, match=said):
        cli.one_pass(table(("app", app)), World(), 2000.0)


@pytest.mark.parametrize("intent, cutoff, wake", [
    (None, 0, 0), ({"pk": {"S": "intent#live"}, "wake_pending": {"N": "3"}}, 0, 3),
    ({"pk": {"S": "intent#live"}, "seq": {"N": "7"}, "op": {"M": {"kind": {"S": "back"}, "seq": {"N": "7"}, "at": {"N": "10"}}}}, 7, 0),
    ({"pk": {"S": "intent#live"}, "seq": {"N": "9"}, "op": {"M": {"kind": {"S": "sleep"}, "seq": {"N": "9"}, "at": {"N": "1990"}}}}, 9, 0),
    ({"pk": {"S": "intent#live"}, "seq": {"N": "9"}, "op": {"M": {"kind": {"S": "sleep"}, "seq": {"N": "9"}, "at": {"N": "10"}}}}, 9, 0),
])
def test_the_cutoff_is_the_raw_sequence_of_intent_live_never_a_value_derived_from_what_is_wanted(intent, cutoff, wake):
    got = passed(intent=intent)
    assert (got["cutoff"], got["wake"]) == (cutoff, wake)


@pytest.mark.parametrize("intent", [{"pk": {"S": "intent#live"}, "wake_pending": {"S": "two"}}, {"pk": {"S": "intent#live"}, "seq": {"N": "3"}},
                                    {"pk": {"S": "intent#live"}, "seq": {"N": "3"}, "op": {"M": {"kind": {"S": "sleep"}, "seq": {"N": "3"}, "at": {"N": "10"}, "force": {"BOOL": True}}}}])
def test_what_is_wanted_that_does_not_read_is_refused(intent):
    with pytest.raises(cli.Refused, match="what is wanted"):
        passed(intent=intent)


@pytest.mark.parametrize("key, other", [("task", TASK + "x"), ("definition", DEFN + "x"), ("address", "3.15.1.9"), ("start", "s-2"), ("seq", 5),
                                        ("version", 13), ("published", dict(PUBLISHED, id="/change/COTHER"))])
def test_two_passes_that_differ_in_anything_the_write_binds_are_refused(key, other):
    first = passed()
    with pytest.raises(cli.Refused, match=f"differ in {key}"):
        cli.agreed(first, dict(first, **{key: other}))
    assert cli.agreed(first, dict(first, cutoff=99, wake=5)) is None      # an intent or a wake after R1 is the bootstrap's cutoff, not a difference


# --- part 3: the attempt's record, the one write, its outcomes; and the real owner from the state it writes ---

import os
import threading

EPOCH = "e" * 32
OWNER = cli.load("owner")


def ours(epoch, **other):
    """A line of the attempts' record as this command writes it for this account and function."""
    return dict({"epoch": epoch, "account": ACCOUNT, "region": "us-east-2", "table": "testrobin-lifecycle", "key": "app", "function": "testrobin-owner"}, **other)


@pytest.fixture
def record(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "EPOCHS", tmp_path / "testrobin" / "owner_epochs.jsonl")
    return cli.EPOCHS


def test_the_attempt_is_one_complete_line_forced_to_disk_in_a_private_folder(record, monkeypatch):
    synced, real = [], os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(fd) or real(fd))
    cli.record_attempt(ours(EPOCH, cutoff=7))
    assert record.read_text() == json.dumps(ours(EPOCH, cutoff=7), sort_keys=True) + "\n" and len(synced) == 3      # the file, its folder, the folder's parent
    assert oct(record.parent.stat().st_mode & 0o777) == "0o700" and oct(record.stat().st_mode & 0o777) == "0o600"
    cli.record_attempt(ours("f" * 32))
    assert len(synced) == 6 and cli.sent_epochs(ACCOUNT) == {EPOCH, "f" * 32}      # on EVERY append: an existing file proves no sync


def test_concurrent_attempts_each_leave_one_whole_line(record):
    threads = [threading.Thread(target=cli.record_attempt, args=({"epoch": f"{n:032x}", "pad": "x" * 3000},)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = record.read_text().splitlines()
    assert len(lines) == 16 and {json.loads(line)["epoch"] for line in lines} == {f"{n:032x}" for n in range(16)}


def test_an_attempt_written_in_part_raises_and_a_broken_line_is_no_epoch(record, monkeypatch):
    with monkeypatch.context() as planted:
        planted.setattr(os, "write", lambda fd, data: len(data) - 1)
        with pytest.raises(OSError, match="in part"):
            cli.record_attempt({"epoch": EPOCH})
    record.write_text(json.dumps(ours(EPOCH)) + '\n{"epo\nnot json\n[1]\n')
    assert cli.sent_epochs(ACCOUNT) == {EPOCH}


@pytest.mark.parametrize("other", [{"account": "999999999999"}, {"region": "us-west-2"}, {"table": "other"}, {"key": "intent#live"},
                                   {"function": "testrobin-lifecycle"}, {"epoch": ""}, {"epoch": 5}])
def test_only_this_accounts_records_for_this_function_count_as_sent(record, other):
    """#617's answer 8: the local record is scoped and parsed; another account's or function's line is never ours."""
    cli.record_attempt(ours("a" * 32))
    cli.record_attempt(dict(ours("b" * 32), **other))
    record.write_text(record.read_text() + '{"epoch": "' + "c" * 32 + '"}\n')      # an unscoped line, as a raw diagnostic would show it
    assert cli.sent_epochs(ACCOUNT) == {"a" * 32}


BOUND = {"task": TASK, "definition": DEFN, "address": ADDRESS, "start": "s-1", "seq": None, "version": 12, "journal": JOURNAL,
         "published": {"rev": 5, "address": ADDRESS, "id": CHANGE, "claim": CLAIM}, "cutoff": 7, "wake": 2}


def test_the_first_state_is_proving_at_the_load_balancer_with_the_cutoff_and_the_wake_unserved():
    state = cli.owner_state(EPOCH, dict(BOUND, seq=41), 2000.0)
    assert state == {"epoch": EPOCH, "phase": "proving", "route": "alb", "task": TASK, "definition": DEFN, "address": ADDRESS, "start": None,
                     "seq_floor": 41, "wake": {"pending": 2, "served": 0}, "back_seen": 7, "sleep_seen": 7,
                     "done": [{"what": "activated", "at": 2000.0, "cutoff": 7}]}
    assert cli.owner_state(EPOCH, BOUND, 2000.0)["seq_floor"] == 0


def write_params(bound=BOUND, epoch=EPOCH, at=2000.0):
    journal = dict(bound["journal"], active={"epoch": epoch, "at": "1970-01-01T00:33:20Z"})
    return {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "UpdateExpression": "SET #o = :o, #ov = :one, #j = :j, #jv = :jn",
            "ConditionExpression": "attribute_not_exists(#o) AND attribute_not_exists(#ov) AND #jv = :jv AND attribute_not_exists(#c)",
            "ExpressionAttributeNames": {"#o": "owner", "#ov": "owner_version", "#j": "origin_journal", "#jv": "origin_version", "#c": "deploy_claim"},
            "ExpressionAttributeValues": {":o": {"S": json.dumps(cli.owner_state(epoch, bound, at), sort_keys=True)}, ":one": {"N": "1"},
                                          ":j": {"S": json.dumps(journal, sort_keys=True)}, ":jn": {"N": "13"}, ":jv": {"N": "12"}},
            "ReturnValues": "NONE"}


@pytest.mark.parametrize("error, said", [(None, "ok"), ("ConditionalCheckFailedException", "conflict"), ("ProvisionedThroughputExceededException", "unknown")])
def test_the_one_write_sets_four_attributes_on_its_conditions_and_says_only_a_failed_condition_is_not_applied(error, said):
    ddb = client("dynamodb")
    stub = Stubber(ddb)
    if error:
        stub.add_client_error("update_item", service_error_code=error, http_status_code=400, expected_params=write_params())
    else:
        stub.add_response("update_item", {}, write_params())
    stub.activate()
    assert cli.written(ddb, BOUND, EPOCH, cli.owner_state(EPOCH, BOUND, 2000.0), 2000.0) == said
    stub.assert_no_pending_responses()


def owned(epoch=EPOCH, journal=JOURNAL):
    return item(dict(journal, active={"epoch": epoch, "at": "1970-01-01T00:33:20Z"}), 13, owner={"S": json.dumps(cli.owner_state(epoch, BOUND, 2000.0))},
                owner_version={"N": "1"})


class Activation:
    """--activate's world for the outcomes: the setup and the two passes as given, the item read and written in turn."""

    def __init__(self, monkeypatch, before=None, after=(), write=None, reads=None, refused=None, account_fails=False):
        self.setups, self.fresh, self.shown = [], 0, []
        monkeypatch.setattr(cli, "account_of", lambda clients: ACCOUNT if not account_fails else (_ for _ in ()).throw(cli.Refused("the account could not be read (Throttling)")))
        monkeypatch.setattr(cli, "zone_of", lambda clients: ZONE_ID)
        monkeypatch.setattr(cli, "ready_setup", lambda clients, want, fetch: self.setups.append(want) if refused is None else (_ for _ in ()).throw(cli.Refused(refused)))
        world = World(gates=[("answered", 200, {"gate": GATE})])
        world.fresh = lambda: setattr(self, "fresh", self.fresh + 1)
        monkeypatch.setattr(cli, "activation_world", lambda clients, account, zone: world)
        ddb = client("dynamodb")
        self.stub = stub = Stubber(ddb)
        key = lambda name: {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": name}}, "ConsistentRead": True}      # noqa: E731
        stub.add_response("get_item", {"Item": before if before is not None else item()}, key("app"))
        if before is None and refused is None and not account_fails:
            for _ in range(reads if reads is not None else 2):
                stub.add_response("get_item", {"Item": item()}, key("app"))
                stub.add_response("get_item", {"Item": {"pk": {"S": "intent#live"}, "seq": {"N": "7"}, "op": {"M": {"kind": {"S": "back"}, "seq": {"N": "7"}, "at": {"N": "10"}}}}},
                                  key("intent#live"))
            if write is not None:
                if write == "ok":
                    stub.add_response("update_item", {}, write_params(dict(BOUND, wake=0)))
                else:
                    stub.add_client_error("update_item", service_error_code=write, http_status_code=400, expected_params=write_params(dict(BOUND, wake=0)))
            for answer in after:
                if answer == "fails":
                    stub.add_client_error("get_item", service_error_code="InternalServerError", http_status_code=500, expected_params=key("app"))
                else:
                    stub.add_response("get_item", {"Item": answer}, key("app"))
        stub.activate()
        self.clients, self.clock, self.slept = {"dynamodb": ddb}, [0.0], []

    def run(self):
        def sleep(seconds):
            self.slept.append(seconds)
            self.clock[0] += seconds
        said = cli.activate(self.clients, show=lambda: self.shown.append("status"), fetch=None, now=lambda: 2000.0, clock=lambda: self.clock[0],
                            sleep=sleep, new_epoch=lambda: EPOCH)
        self.stub.assert_no_pending_responses()
        return said


def test_an_activation_reads_the_setup_and_both_passes_records_the_attempt_writes_once_and_finds_its_epoch(monkeypatch, record, capsys):
    act = Activation(monkeypatch, write="ok", after=[owned()])
    assert act.run() == 0
    out = capsys.readouterr().out
    assert "ACTIVATED: epoch " + EPOCH in out and "cutoff of the intents: 7" in out and len(act.setups) == 2 and act.fresh == 1
    line = json.loads(record.read_text())
    assert (line["epoch"], line["task"], line["start"], line["cutoff"], line["wake"], line["key"], line["function"]) == (EPOCH, TASK, "s-1", 7, 0, "app", "testrobin-owner")
    assert "secret" not in record.read_text().lower() and "credential" not in record.read_text().lower()


def test_a_confirmed_write_whose_status_cannot_be_read_says_so_and_ends_with_0(monkeypatch, record, capsys):
    assert Activation(monkeypatch, write="ok", after=["fails"]).run() == 0
    assert "the write is confirmed, and the status is unavailable" in capsys.readouterr().out


@pytest.mark.parametrize("after, earlier, code, said", [
    ([owned("f" * 32)], True, 0, "one this command sent earlier"), ([owned("f" * 32)], False, 1, "NOT one this command sent"),
    ([item(dict(JOURNAL, rev=6))], False, 1, "REFUSED by the item's condition"),
    ([item(**CLAIMED)], False, 1, "a bootstrap deploy claimed the item")])      # a claim that landed after R2 (b2.4)
def test_a_failed_condition_reads_what_is_there_and_never_writes_again(monkeypatch, record, capsys, after, earlier, code, said):
    if earlier:
        cli.record_attempt(ours("f" * 32))
    assert Activation(monkeypatch, write="ConditionalCheckFailedException", after=after).run() == code
    assert said in capsys.readouterr().out


def test_a_write_whose_answer_is_lost_is_found_by_reads_three_seconds_apart(monkeypatch, record, capsys):
    act = Activation(monkeypatch, write="InternalServerError", after=[item(), item(), owned()])
    assert act.run() == 0 and act.slept == [3.0, 3.0]
    assert "the write's answer was lost and the epoch is found on the item" in capsys.readouterr().out


def test_a_write_never_found_is_not_known_within_a_monotonic_budget_and_is_never_sent_again(monkeypatch, record, capsys):
    act = Activation(monkeypatch, write="InternalServerError", after=[item()] * 20)
    assert act.run() == 2 and act.slept == [3.0] * 20 and act.clock[0] == 60.0      # no read begun at 60 s; the Stubber holds no second write
    out = capsys.readouterr().out
    assert "NOT KNOWN whether the write of epoch " + EPOCH + " applied" in out and "never sent again" in out


@pytest.mark.parametrize("before, earlier, code", [(owned(), True, 0), (owned(), False, 1)])
def test_an_item_that_holds_an_owner_only_shows_its_status_before_anything_else_is_read(monkeypatch, record, capsys, before, earlier, code):
    if earlier:
        cli.record_attempt(ours(EPOCH))
    cli.record_attempt(ours(EPOCH, account="999999999999") if not earlier else ours("0" * 32))      # never ours: another account's line
    act = Activation(monkeypatch, before=before)
    assert act.run() == code and act.shown == ["status"] and act.setups == []
    assert "an owner is active already: epoch " + EPOCH in capsys.readouterr().out


def test_an_item_that_does_not_read_as_one_activation_or_none_is_refused_with_its_status(monkeypatch, record, capsys):
    act = Activation(monkeypatch, before=item(origin_journal={"S": json.dumps(dict(JOURNAL, active={"epoch": EPOCH}))}))
    assert act.run() == 1 and act.shown == ["status"] and act.setups == []
    assert "REFUSED, nothing was sent: the item does not read as one activation" in capsys.readouterr().out


def test_a_setup_that_is_not_ready_is_refused_and_nothing_is_recorded_or_written(monkeypatch, record, capsys):
    assert Activation(monkeypatch, refused="its reservation reads 0, not 1").run() == 1
    assert "REFUSED, nothing was sent: its reservation reads 0" in capsys.readouterr().out and not record.exists()


def test_two_passes_that_differ_are_refused_and_nothing_is_recorded_or_written(monkeypatch, record, capsys):
    act = Activation(monkeypatch, reads=2)
    act_world = cli.activation_world(None, ACCOUNT, ZONE_ID)
    act_world.gates = [("answered", 200, {"gate": GATE}), ("answered", 200, {"gate": dict(GATE, seq=3)})]
    assert act.run() == 1 and not record.exists()
    assert "differ in seq" in capsys.readouterr().out


def test_an_attempt_that_cannot_be_recorded_is_never_written(monkeypatch, record, capsys):
    act = Activation(monkeypatch)
    monkeypatch.setattr(cli, "record_attempt", lambda line: (_ for _ in ()).throw(PermissionError(13, "denied")))
    assert act.run() == 1 and "could not be recorded durably" in capsys.readouterr().out


class Run:
    """owner.step's env, from the state activation writes: the bound task ready and its gate confirming each command."""

    def __init__(self, state, want):
        self.version, self.state, self.want, self.commands = 1, json.loads(json.dumps(state)), want, []

    def load(self):
        return self.version, json.loads(json.dumps(self.state))

    def save(self, version, state):
        assert version == self.version
        self.version, self.state = version + 1, json.loads(json.dumps(state))
        return "ok"

    def wanted(self):
        return dict(self.want)

    def service(self):
        return dict(SNAP)

    def ready(self):
        return "answered", 200, {"ready": True, "task": TASK, "start": "s-1"}

    def gate(self, command):
        self.commands.append(command)
        return "answered", 200, dict(command, work=WORK, busy=False)

    def now(self):
        return 2100.0

    def new_id(self):
        return f"op-{len(self.commands)}"


@pytest.mark.parametrize("seq, wake", [(None, 0), (41, 3)])
def test_the_real_owner_goes_from_the_written_state_through_proving_and_opening_to_awake(seq, wake):
    old_back = {"kind": "back", "seq": 7, "old": True}   # the latest route intent through the cutoff (wanted_of's typed value, v .17)
    run = Run(cli.owner_state(EPOCH, dict(BOUND, seq=seq, wake=wake), 2000.0), {"sleep": 7, "wake": wake, "route": old_back})
    phases = []
    while run.state["phase"] != "awake" and len(phases) < 6:
        OWNER.step(run)
        phases.append(run.state["phase"])
    assert phases == ["opening", "awake"] and run.commands[-1]["admission"] == "open" and run.commands[-1]["seq"] > (seq or 0)
    assert run.state["wake"] == {"pending": wake, "served": wake} and run.state["start"] == "s-1" and run.state["gate"]["admission"] == "open"
    assert run.state["sleep_seen"] == 7 and run.state["back_seen"] == 7      # the intents through the cutoff were not executed
    assert run.state["route"] == "alb" and not any("refused" in d["what"] for d in run.state["done"])      # nor refused: seen


def test_an_intent_written_after_the_cutoff_is_acted_on_as_usual():
    """v .17: a route intent of the activation's epoch and generation, written after the cutoff, is acted on at the
    first step: a leave is latched (the activated owner is not at a quiet alb while it proves its task)."""
    leave = {"kind": "leave", "seq": 8, "epoch": EPOCH, "gen": 0, "old": False}
    run = Run(cli.owner_state(EPOCH, BOUND, 2000.0), {"sleep": 0, "wake": 2, "route": leave})
    OWNER.step(run)
    assert run.state["leave_seen"] == 8 and run.state["route"] == "leaving" and run.state["goal"]["kind"] == "leave"


def test_main_hands_activate_its_clients_and_the_status_as_its_read_only_path(monkeypatch):
    seen, journal = {}, (lambda: [])
    monkeypatch.setattr(cli, "activate", lambda clients, show: seen.update(clients=clients, show=show) or 7)
    monkeypatch.setattr(cli, "status", lambda clients, journal: seen.update(status=(clients, journal)) or 0)
    assert cli.main(["--activate"], clients={"dynamodb": "d"}, journal=journal) == 7
    seen["show"]()
    assert seen["clients"] == {"dynamodb": "d"} and seen["status"] == ({"dynamodb": "d"}, journal)


def test_the_activation_clients_try_once_and_wait_briefly():
    made = cli.activators()
    assert set(made) == {"sts", "route53", "lambda", "events", "ecs", "ec2", "dynamodb", "ssm"}
    for name, c in made.items():
        assert c.meta.config.retries.get("total_max_attempts") == 1 and c.meta.config.read_timeout <= 10 and c.meta.config.connect_timeout <= 5


def test_an_owner_whose_attribution_cannot_be_read_is_shown_and_never_claimed(monkeypatch, record, capsys):
    cli.record_attempt(ours(EPOCH))
    act = Activation(monkeypatch, before=owned(), account_fails=True)
    assert act.run() == 1 and act.shown == ["status"] and act.setups == []
    assert "whether this command sent it is NOT KNOWN (the account could not be read (Throttling))" in capsys.readouterr().out


def test_an_account_that_cannot_be_read_refuses_an_activation_before_anything_else(monkeypatch, record, capsys):
    act = Activation(monkeypatch, account_fails=True)
    assert act.run() == 1 and act.setups == [] and not record.exists()
    assert "REFUSED, nothing was sent: the account could not be read (Throttling)" in capsys.readouterr().out


@pytest.mark.parametrize("before", [True, False])
def test_an_attempts_record_that_does_not_decode_makes_the_attribution_not_known_never_not_ours(monkeypatch, record, capsys, before):
    """The bytes are only read; an owner is never called "not ours" on them."""
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_bytes(json.dumps(ours(EPOCH)).encode() + b"\n\xff\xfe\n")
    kept = record.read_bytes()
    if before:
        act = Activation(monkeypatch, before=owned())
        assert act.run() == 1 and act.shown == ["status"]
        assert "an owner is active already: epoch " + EPOCH + ", whether this command sent it is NOT KNOWN (the attempts' record could not be read)" in capsys.readouterr().out
    else:
        monkeypatch.setattr(cli, "record_attempt", lambda line: None)          # the attempt is recorded elsewhere here; the read is the point
        act = Activation(monkeypatch, write="ConditionalCheckFailedException", after=[owned("f" * 32)])
        assert act.run() == 1
        assert "the item holds the owner " + "f" * 32 + ", whether this command sent it is NOT KNOWN" in capsys.readouterr().out
    assert record.read_bytes() == kept


def test_an_append_waits_for_the_lock_another_writer_holds(record):
    """Serialized against other appends: while another holder has the record's exclusive lock, nothing is written."""
    import fcntl
    import time
    record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record.touch()
    holder = os.open(record, os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)
    writer = threading.Thread(target=cli.record_attempt, args=(ours(EPOCH),))
    writer.start()
    time.sleep(0.3)
    assert record.read_text() == "" and writer.is_alive()
    fcntl.flock(holder, fcntl.LOCK_UN)
    os.close(holder)
    writer.join(5)
    assert not writer.is_alive() and json.loads(record.read_text())["epoch"] == EPOCH


# --- a torn tail an earlier append left; the durability barrier on every append ---

import stat


@pytest.mark.parametrize("cut", ["half", "last_newline"])
def test_an_attempt_after_bytes_an_earlier_append_really_left_is_a_line_of_its_own(monkeypatch, record, cut):
    real = os.write

    def partial(fd, data):
        amount = len(data) // 2 if cut == "half" else len(data) - 1
        assert real(fd, data[:amount]) == amount
        return amount
    with monkeypatch.context() as planted:
        planted.setattr(os, "write", partial)
        with pytest.raises(OSError, match="written in part"):
            cli.record_attempt(ours("f" * 32))
    left = record.read_bytes()
    assert left and not left.endswith(b"\n")
    cli.record_attempt(ours(EPOCH))
    assert record.read_bytes().startswith(left) and EPOCH in cli.sent_epochs(ACCOUNT)      # the earlier bytes stay; this record parses


def test_a_tail_a_lost_process_left_is_kept_and_the_next_record_starts_its_own_line(record):
    record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record.write_bytes(json.dumps(ours("a" * 32)).encode() + b"\n" + b'{"epoch": "bbbb')
    cli.record_attempt(ours(EPOCH))
    assert record.read_bytes().endswith(b'{"epoch": "bbbb\n' + json.dumps(ours(EPOCH), sort_keys=True).encode() + b"\n")
    assert cli.sent_epochs(ACCOUNT) == {"a" * 32, EPOCH}


@pytest.mark.parametrize("failing", ["folder", "parent"])
def test_every_append_syncs_the_file_its_folder_and_their_parent_and_a_failed_sync_is_never_taken_as_done(monkeypatch, record, failing):
    record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    real, seen = os.fsync, []
    folder, parent = os.stat(record.parent).st_ino, os.stat(record.parent.parent).st_ino

    def sync(fd):
        found = os.fstat(fd)
        kind = "file" if not stat.S_ISDIR(found.st_mode) else {folder: "folder", parent: "parent"}.get(found.st_ino, "other")
        seen.append(kind)
        if kind == failing:
            raise OSError(f"controlled {kind} sync failure")
        return real(fd)
    monkeypatch.setattr(os, "fsync", sync)
    for _ in range(2):                                  # the file exists the second time: that proves nothing
        with pytest.raises(OSError, match=f"controlled {failing} sync failure"):
            cli.record_attempt(ours(EPOCH))
    assert seen == (["file", "folder"] if failing == "folder" else ["file", "folder", "parent"]) * 2


# --- b2.4: a bootstrap deploy's claim excludes activation (the adapter's contract, section 9, v .17 to .19) ------------------

SENT_TARGET = {"definition": DEFN, "image": DEPLOY["image"]}


@pytest.mark.parametrize("held", [DEPLOY_CLAIM, dict(DEPLOY_CLAIM, phase="recorded", target=SENT_TARGET), dict(DEPLOY_CLAIM, phase="sent", target=SENT_TARGET, attempt="f" * 32),
                                  dict(DEPLOY_CLAIM, phase="sent", target=SENT_TARGET, attempt="f" * 32, outcome={"said": "refused", "code": "AccessDeniedException"})])
def test_one_pass_refuses_an_item_that_a_bootstrap_deploy_holds_in_every_phase(held):
    with pytest.raises(cli.Refused, match=r"a bootstrap deploy holds the item \(" + held["phase"]):
        passed(app=item(deploy_claim={"S": json.dumps(held, sort_keys=True)}))


@pytest.mark.parametrize("raw", [{"S": "{"}, {"N": "1"}, {"S": json.dumps(dict(DEPLOY_CLAIM, phase="done"), sort_keys=True)},
                                 {"S": json.dumps(dict(reversed(list(DEPLOY_CLAIM.items()))))}])
def test_one_pass_refuses_a_deploy_claim_that_does_not_read_as_unreadable_never_as_absent(raw):
    with pytest.raises(cli.Refused, match="the deploy's claim on the item is UNREADABLE"):
        passed(app=item(deploy_claim=raw))


def test_a_claim_acquired_between_the_two_passes_refuses_activation_before_any_attempt_or_write(monkeypatch, record, capsys):
    act = Activation(monkeypatch, reads=1)
    act.stub.add_response("get_item", {"Item": item(**CLAIMED)}, {"TableName": "testrobin-lifecycle", "Key": {"pk": {"S": "app"}}, "ConsistentRead": True})
    assert act.run() == 1
    assert "REFUSED, nothing was sent: a bootstrap deploy holds the item (claimed, id " + "c" * 32 in capsys.readouterr().out
    assert not record.exists()
