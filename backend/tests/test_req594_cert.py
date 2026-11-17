"""REQ-594 clause 6: deploy/aws/cert/cert.py keeps the app's certificate (certificate plan, sections 2 to 4).

The rules (when to renew, how long to wait after a failure, when the administrator is told, the mode) are tested as they are.
The order itself runs the real `acme` library against a local stand-in for Let's Encrypt, over HTTP: it answers the
directory, nonces, the account, the order, the authorization with its DNS challenge, the finalization and the
certificate, which it signs with a test authority for the CSR it was sent, and renewal information when asked to.
It validates the challenge as Let's Encrypt does: the TXT value in the stand-in Route 53 must be the one the account's
key gives. Stand-ins for DynamoDB, SSM and Route 53 keep state and fail with the services' own error codes.
The tests that order need `acme` installed (deploy/aws/cert/requirements.txt); without it they are skipped.
"""
import base64
import datetime
import hashlib
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("testrobin_cert", ROOT / "deploy" / "aws" / "cert" / "cert.py")
cert = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cert)

UTC = datetime.timezone.utc
T0 = datetime.datetime(2026, 11, 17, 12, 0, tzinfo=UTC)


def days(n):
    return datetime.timedelta(days=n)


# --- the rules ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("env, text", [
    ({}, "CERT_MODE must be staging or production, not None"),
    ({"CERT_MODE": "prod"}, "not 'prod'"),
    ({"CERT_MODE": "Production"}, "not 'Production'"),
    ({"CERT_MODE": "staging"}, "LIFECYCLE_TABLE is not set"),
    ({"CERT_MODE": "staging", "LIFECYCLE_TABLE": "t"}, "HOSTED_ZONE_ID is not set"),
])
def test_a_wrong_mode_or_a_missing_name_stops_the_function(env, text):
    with pytest.raises(RuntimeError, match=text):
        cert.settings(env)


def test_each_mode_has_its_own_service_and_parameters():
    assert cert.settings({"CERT_MODE": "staging", "LIFECYCLE_TABLE": "t", "HOSTED_ZONE_ID": "Z"}) == ("staging", "t", "Z")
    assert "staging" in cert.DIRECTORIES["staging"] and "staging" not in cert.DIRECTORIES["production"]
    assert cert.PREFIXES == {"staging": "/testrobin/staging/", "production": "/testrobin/"}


@pytest.mark.parametrize("lifetime, third_at", [(days(90), days(60)), (days(64), days(64) * 2 / 3),
                                                (days(45), days(30)), (datetime.timedelta(hours=160), datetime.timedelta(hours=160) * 2 / 3)])
def test_renewal_comes_with_a_third_of_the_lifetime_left_whatever_the_lifetime(lifetime, third_at):
    when, why = cert.renewal(T0, T0 + lifetime)
    assert when == T0 + third_at and why == "a third of the lifetime left"
    second = datetime.timedelta(seconds=1)
    assert cert.renewal(T0, T0 + lifetime, suggested=when + second) == (when, "a third of the lifetime left")
    assert cert.renewal(T0, T0 + lifetime, suggested=when - second) == (when - second, "renewal information")
    assert cert.renewal(T0, T0 + lifetime, suggested=when) == (when, "renewal information")


def test_the_wait_after_a_failure_is_twelve_hours_without_an_order_and_a_day_with_one():
    hours = lambda n: T0 + datetime.timedelta(hours=n)   # noqa: E731
    assert cert.waits({}, T0) == 0 and cert.waits({"failures": 3}, T0) == 0   # only retry_after says to wait
    record = {}
    cert.failed(record, "x", False, T0)
    assert record["retry_after"] == cert.iso(hours(12)) and record["last_try"] == cert.iso(T0)
    assert cert.waits(record, hours(11)) == 3600 and cert.waits(record, hours(12)) == 0
    ordered = {}
    cert.failed(ordered, "x", True, T0)
    assert cert.waits(ordered, hours(12)) == 12 * 3600 and cert.waits(ordered, hours(23)) == 3600
    assert cert.waits(ordered, hours(24)) == 0


def test_the_retry_time_only_moves_later():
    hours = lambda n: T0 + datetime.timedelta(hours=n)   # noqa: E731
    record = {}
    cert.failed(record, "an order", True, T0)                 # no try before T0 + 24 h
    cert.failed(record, "something small", False, hours(1))   # would allow T0 + 13 h: must not shorten the day
    assert record["retry_after"] == cert.iso(hours(24)) and record["failures"] == 2
    cert.failed(record, "something small", False, hours(20))  # T0 + 32 h is later: it moves
    assert record["retry_after"] == cert.iso(hours(32))
    cert.failed(record, "an old open try", True, hours(33), since=hours(2))   # T0 + 26 h is earlier: it stays
    assert record["retry_after"] == cert.iso(hours(32)) and record["last_try"] == cert.iso(hours(2))


def test_igor_is_told_from_the_second_failure_or_with_less_than_fourteen_days_left():
    assert cert.report({"failures": 0}, T0) is None
    assert cert.report({"failures": 1}, T0) is None                              # nothing stored yet, first failure
    assert cert.report({"failures": 1, "not_after": cert.iso(T0 + days(15))}, T0) is None
    assert "less than 14 days" in cert.report({"failures": 1, "not_after": cert.iso(T0 + days(13))}, T0)
    assert cert.report({"failures": 2, "not_after": cert.iso(T0 + days(60))}, T0) == "2 failed renewals in a row"


@pytest.mark.parametrize("value", ["", "x", "-----BEGIN CERTIFICATE-----\nA\n-----END CERTIFICATE-----\n",
                                   "junk-----BEGIN CERTIFICATE-----\nA\n-----END CERTIFICATE-----\n"])
def test_a_stored_value_that_is_not_a_key_then_a_chain_is_not_a_pair(value):
    with pytest.raises(ValueError):
        cert.split_pair(value)


# --- stand-ins for AWS ----------------------------------------------------------------------------------------------

class ServiceError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class Dynamo:
    """The item `cert`. `fail` names what is refused: "lease", "read", "save" (every write of the record), "final"
    (only the write that also gives the lease back) or "release"."""

    def __init__(self):
        self.item, self.fail, self.saves = None, set(), []

    def update_item(self, **kw):
        item, values, expression = dict(self.item or {}), kw["ExpressionAttributeValues"], kw["UpdateExpression"]
        if expression.startswith("SET lease_until"):
            if "lease" in self.fail:
                raise ServiceError("AccessDeniedException")
            assert kw["ConditionExpression"] == "attribute_not_exists(lease_until) OR lease_until < :now"
            if "lease_until" in item and not int(item["lease_until"]["N"]) < int(values[":now"]["N"]):
                raise ServiceError("ConditionalCheckFailedException")
            item.update(lease_until=values[":until"], lease_owner=values[":me"])
        else:
            assert kw["ConditionExpression"] == "lease_owner = :me"
            release = expression.endswith("REMOVE lease_until, lease_owner")
            writes = expression.startswith("SET #r = :record")
            assert writes or expression == "REMOVE lease_until, lease_owner"
            if item.get("lease_owner") != values[":me"]:
                raise ServiceError("ConditionalCheckFailedException")
            if (writes and ("save" in self.fail or (release and "final" in self.fail))) or \
                    (not writes and "release" in self.fail):
                raise ServiceError("ProvisionedThroughputExceededException")
            if writes:
                assert kw["ExpressionAttributeNames"] == {"#r": "record"}
                item["record"] = values[":record"]
                self.saves.append(("final" if release else "attempt", json.loads(values[":record"]["S"])))
            if release:
                item.pop("lease_until"), item.pop("lease_owner")
        self.item = dict(item, pk={"S": "cert"})

    def get_item(self, **kw):
        assert kw["Key"] == {"pk": {"S": "cert"}} and kw["ConsistentRead"] is True
        if "read" in self.fail:
            raise ServiceError("AccessDeniedException")
        return {"Item": self.item} if self.item else {}

    def record(self, mode="staging"):
        return json.loads(self.item["record"]["S"])[mode]

    def seed(self, record, mode="staging"):
        self.item = {"pk": {"S": "cert"}, "record": {"S": json.dumps({mode: record})}}


class Ssm:
    def __init__(self):
        self.values, self.puts, self.overwrite, self.fail_read, self.fail_put = {}, [], {}, None, None

    def get_parameter(self, Name, WithDecryption):
        assert WithDecryption is True
        if self.fail_read:
            raise ServiceError(self.fail_read)
        if Name not in self.values:
            raise ServiceError("ParameterNotFound")
        return {"Parameter": {"Value": self.values[Name]}}

    def put_parameter(self, Name, Value, Type, Tier, Overwrite):
        assert (Type, Tier) == ("SecureString", "Advanced")
        if self.fail_put == Name:
            raise ServiceError("AccessDeniedException")
        if Name in self.values and not Overwrite:
            raise ServiceError("ParameterAlreadyExists")
        self.values[Name] = Value
        self.puts.append(Name)
        self.overwrite[Name] = Overwrite


class Route53:
    def __init__(self):
        self.txt, self.changes, self.pending, self.never_in_sync = None, [], 1, False

    def list_resource_record_sets(self, HostedZoneId, StartRecordName, StartRecordType, MaxItems):
        assert (HostedZoneId, StartRecordName, StartRecordType) == ("Z1", cert.CHALLENGE, "TXT")
        other = {"Name": "b.app.testrobin.ai.", "Type": "TXT", "ResourceRecords": [{"Value": '"x"'}]}
        mine = {"Name": cert.CHALLENGE, "Type": "TXT", "ResourceRecords": [{"Value": v} for v in self.txt or []]}
        return {"ResourceRecordSets": [mine if self.txt else other]}   # Route 53 answers with the next name when ours is not there

    def change_resource_record_sets(self, HostedZoneId, ChangeBatch):
        [change] = ChangeBatch["Changes"]
        rrset = change["ResourceRecordSet"]
        assert (HostedZoneId, rrset["Name"], rrset["Type"]) == ("Z1", cert.CHALLENGE, "TXT")
        values = [r["Value"] for r in rrset["ResourceRecords"]]
        if change["Action"] == "DELETE":
            assert values == self.txt, "Route 53 deletes only a record given exactly as it is"
            self.txt = None
        else:
            assert change["Action"] == "UPSERT"
            self.txt = values
        self.changes.append(change["Action"])
        self.pending = 1
        return {"ChangeInfo": {"Id": f"/change/{len(self.changes)}"}}

    def get_change(self, Id):
        if self.never_in_sync:
            return {"ChangeInfo": {"Status": "PENDING"}}
        self.pending -= 1
        return {"ChangeInfo": {"Status": "PENDING" if self.pending >= 0 else "INSYNC"}}


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(cert.time, "sleep", lambda seconds: None)
    clients = {"dynamodb": Dynamo(), "ssm": Ssm(), "route53": Route53()}
    return clients, cert.Aws("t", "Z1", clients)


# --- without ACME: what a run does before it could order ------------------------------------------------------------

def no_client(*args):
    raise AssertionError("no ACME call may be made")


def test_a_second_run_finds_the_lease_and_ends_at_once(world):
    clients, aws = world
    assert aws.lease("first", T0) is True
    assert cert.run("staging", aws, "second", now=T0, make_client=no_client) == {"result": "another run holds the lease"}
    assert clients["dynamodb"].item["lease_owner"] == {"S": "first"} and "record" not in clients["dynamodb"].item
    later = T0 + datetime.timedelta(seconds=cert.LEASE_SECONDS + 1)   # a run that died frees its lease by itself
    assert aws.lease("third", later) is True


@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException", "InternalServerError"])
def test_a_pair_that_cannot_be_read_is_unknown_and_nothing_is_ordered(world, code):
    clients, aws = world
    clients["ssm"].fail_read = code
    result = cert.run("production", aws, "r1", now=T0, make_client=no_client)
    assert result == {"result": f"unknown: /testrobin/ORIGIN_TLS_PAIR could not be read ({code})"}
    record = clients["dynamodb"].record("production")
    assert record["result"] == result["result"] and "failures" not in record and clients["ssm"].puts == []
    assert "lease_until" not in clients["dynamodb"].item


def test_a_stored_value_that_is_no_pair_is_unknown_and_is_not_replaced(world):
    clients, aws = world
    clients["ssm"].values["/testrobin/staging/ORIGIN_TLS_PAIR"] = "something else"
    result = cert.run("staging", aws, "r1", now=T0, make_client=no_client)
    assert "holds something that is not a usable pair" in result["result"]
    assert clients["ssm"].values["/testrobin/staging/ORIGIN_TLS_PAIR"] == "something else" and clients["ssm"].puts == []


def test_a_lease_that_cannot_be_taken_is_unknown(world):
    clients, aws = world
    clients["dynamodb"].fail = {"lease"}
    result = cert.run("staging", aws, "r1", now=T0, make_client=no_client)
    assert result == {"result": "unknown: the lease could not be taken (AccessDeniedException)"}


def test_a_leftover_challenge_record_is_deleted_first(world):
    clients, aws = world
    clients["route53"].txt = ['"left-behind"']
    clients["ssm"].fail_read = "ThrottlingException"   # the run goes no further than the read
    cert.run("staging", aws, "r1", now=T0, make_client=no_client)
    assert clients["route53"].txt is None and clients["route53"].changes == ["DELETE"]
    assert clients["dynamodb"].record()["leftover_challenge_deleted"] == cert.iso(T0)


def test_after_a_failure_the_next_run_waits_and_orders_nothing(world):
    clients, aws = world
    clients["dynamodb"].seed({"failures": 1, "last_try": cert.iso(T0), "last_ordered": True, "result": "failed: x",
                              "retry_after": cert.iso(T0 + days(1))})
    soon = T0 + datetime.timedelta(hours=23)
    assert cert.run("staging", aws, "r2", now=soon, make_client=no_client) == {"result": "waiting after a failure, 3600 s more"}
    record = clients["dynamodb"].record()
    assert record["failures"] == 1 and record["last_try"] == cert.iso(T0) and clients["ssm"].puts == []


# --- with ACME: the stand-in for Let's Encrypt ------------------------------------------------------------------------

def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class LetsEncrypt:
    """A local ACME server. Faults: invalid (the challenge fails validation), lose (drop the connection after
    handling the named request once), down (the named request never answers), never_valid (the order stays processing), no_dns (no DNS challenge offered),
    other_name (the certificate is for another name), long_chain (a chain above the parameter's limit)."""

    def __init__(self, route53, lifetime=days(90), ari=None):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        self.x509, self.hashes, self.ec, self.oid = x509, hashes, ec, NameOID
        self.route53, self.lifetime, self.ari = route53, lifetime, ari
        self.fault, self.lost, self.accounts, self.requests, self.orders, self.txt_seen = set(), set(), {}, [], 0, []
        self.csr, self.token = None, b64(b"token-" + bytes(16))
        self.ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test authority")])
        now = datetime.datetime.now(UTC)
        self.ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(self.ca_key.public_key())
                   .serial_number(1).not_valid_before(now - days(1)).not_valid_after(now + days(3650))
                   .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                   .sign(self.ca_key, hashes.SHA256()))
        self.authz_status, self.order_status = "pending", "pending"
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.answer(200, None)

            def do_GET(self):
                outer.handle(self, None)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.handle(self, body)

            def answer(self, status, body, headers=None, kind="application/json"):
                data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
                self.send_response(status)
                self.send_header("Replay-Nonce", b64(hashlib.sha256(str(len(outer.requests)).encode()).digest()))
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def thumbprint(self, jwk):
        canonical = json.dumps({k: jwk[k] for k in ("crv", "kty", "x", "y")}, sort_keys=True, separators=(",", ":"))
        return b64(hashlib.sha256(canonical.encode()).digest())

    def handle(self, http, body):
        path = http.path
        protected = json.loads(unb64(body["protected"])) if body else {}
        payload = json.loads(unb64(body["payload"])) if body and body["payload"] else None
        self.requests.append(path)
        if "down" in self.fault and path in self.fault:   # not reachable at all, however often it is asked
            http.connection.close()
            return
        if path in self.fault and path not in self.lost and "lose" in self.fault:
            self.lost.add(path)
            self.act(path, protected, payload)   # handled, but the answer never arrives
            http.connection.close()
            return
        status, answer, headers, kind = self.act(path, protected, payload)
        http.answer(status, answer, headers, kind)

    def act(self, path, protected, payload):
        u, json_kind = self.url, "application/json"
        if path == "/directory":
            d = {"newNonce": u + "/nonce", "newAccount": u + "/account", "newOrder": u + "/order",
                 "meta": {"termsOfService": u + "/terms"}}
            if self.ari:
                d["renewalInfo"] = u + "/ari"
            return 200, d, {}, json_kind
        if path == "/nonce":
            return 200, None, {}, json_kind
        if path == "/account":
            print_ = self.thumbprint(protected["jwk"])
            assert "contact" not in payload, "the account carries no contact address"
            known = print_ in self.accounts
            self.accounts[print_] = u + "/acct/1"
            self.account = print_
            return (200 if known else 201), {"status": "valid"}, {"Location": u + "/acct/1"}, json_kind
        if path == "/order":
            assert payload["identifiers"] == [{"type": "dns", "value": "app.testrobin.ai"}]
            self.orders += 1
            return 201, self.order_body(), {"Location": u + "/order/1"}, json_kind
        if path == "/order/1":
            return 200, self.order_body(), {}, json_kind
        if path == "/authz/1":
            return 200, self.authz_body(), {}, json_kind
        if path == "/chall/1":
            expected = b64(hashlib.sha256(f"{self.token}.{self.account}".encode()).digest())
            self.txt_seen.append(self.route53.txt)
            good = self.route53.txt == [f'"{expected}"'] and "invalid" not in self.fault
            self.authz_status = "valid" if good else "invalid"
            return 200, self.challenge_body(), {"Link": f'<{u}/authz/1>;rel="up"'}, json_kind
        if path == "/finalize/1":
            self.csr = self.x509.load_der_x509_csr(unb64(payload["csr"]))
            self.order_status = "processing" if "never_valid" in self.fault else "valid"
            return 200, self.order_body(), {}, json_kind
        if path == "/cert/1":
            return 200, self.chain().encode(), {"Link": f'<{u}/cert/1/alt>;rel="alternate"'}, "application/pem-certificate-chain"
        if path.startswith("/ari/"):
            start, end = self.ari
            return 200, {"suggestedWindow": {"start": start.isoformat().replace("+00:00", "Z"),
                                             "end": end.isoformat().replace("+00:00", "Z")}}, {"Retry-After": "21600"}, json_kind
        raise AssertionError(f"the stand-in was asked for {path}")

    def challenge_body(self):
        body = {"type": "dns-01", "url": self.url + "/chall/1", "token": self.token,
                "status": {"pending": "pending", "valid": "valid", "invalid": "invalid"}[self.authz_status]}
        if self.authz_status == "invalid":
            body["error"] = {"type": "urn:ietf:params:acme:error:unauthorized", "detail": "Incorrect TXT record"}
        return body

    def authz_body(self):
        challenge = self.challenge_body()
        if "no_dns" in self.fault:
            challenge = dict(challenge, type="http-01")
        return {"identifier": {"type": "dns", "value": "app.testrobin.ai"}, "status": self.authz_status,
                "challenges": [challenge], "expires": "2030-01-01T00:00:00Z"}

    def order_body(self):
        status = self.order_status
        if status == "pending" and self.authz_status == "valid":
            status = "ready"
        body = {"status": status, "identifiers": [{"type": "dns", "value": "app.testrobin.ai"}],
                "authorizations": [self.url + "/authz/1"], "finalize": self.url + "/finalize/1",
                "expires": "2030-01-01T00:00:00Z"}
        if status == "valid":
            body["certificate"] = self.url + "/cert/1"
        return body

    def chain(self):
        from cryptography.hazmat.primitives import serialization
        x509, now = self.x509, datetime.datetime.now(UTC).replace(microsecond=0)
        name = "other.example" if "other_name" in self.fault else "app.testrobin.ai"
        leaf = (x509.CertificateBuilder().subject_name(x509.Name([])).issuer_name(self.ca.subject)
                .public_key(self.csr.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now).not_valid_after(now + self.lifetime)
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=True)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.ca_key.public_key()),
                               critical=False)   # renewal information is addressed by it
                .sign(self.ca_key, self.hashes.SHA256()))
        pem = lambda c: c.public_bytes(serialization.Encoding.PEM).decode()   # noqa: E731
        return pem(leaf) + pem(self.ca) * (20 if "long_chain" in self.fault else 1)


@pytest.fixture
def le(world, monkeypatch):
    pytest.importorskip("acme", reason="the order's tests need the function's bundle: deploy/aws/cert/requirements.txt")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")   # without it, macOS looks up its proxy settings for every request
    server = LetsEncrypt(world[0]["route53"])
    yield server
    server.close()


def go(world, le, owner="r1", mode="staging", now=None):
    return cert.run(mode, world[1], owner, now=now or datetime.datetime.now(UTC), directory=le.url + "/directory")


def test_the_first_run_issues_stores_one_pair_and_removes_the_challenge(world, le):
    clients, _ = world
    result = go(world, le)
    assert result["result"] == "issued", result
    ssm, r53 = clients["ssm"], clients["route53"]
    assert ssm.puts == ["/testrobin/staging/ACME_ACCOUNT_KEY", "/testrobin/staging/ORIGIN_TLS_PAIR"]
    assert ssm.overwrite == {"/testrobin/staging/ACME_ACCOUNT_KEY": False,    # made once: SSM itself refuses a second
                             "/testrobin/staging/ORIGIN_TLS_PAIR": True}
    key, chain = cert.split_pair(ssm.values["/testrobin/staging/ORIGIN_TLS_PAIR"])
    assert key.startswith("-----BEGIN PRIVATE KEY-----") and chain.count("BEGIN CERTIFICATE") == 2
    cert.check(key, chain)
    assert r53.changes == ["UPSERT", "DELETE"] and r53.txt is None
    assert len(le.txt_seen) == 1 and le.txt_seen[0] and le.authz_status == "valid"   # validated against the record
    assert "/cert/1/alt" not in le.requests                                        # the alternative chain is ignored
    record = clients["dynamodb"].record()
    assert record["mode"] == "staging" and record["result"] == "issued" and record["failures"] == 0
    assert record["serial"] == result["serial"] and record["next_renewal_source"] == "a third of the lifetime left"
    life = cert.parse(record["not_after"]) - cert.parse(record["not_before"])
    assert cert.parse(record["next_renewal"]) == cert.parse(record["not_after"]) - life / 3
    text = json.dumps(record)
    assert "PRIVATE KEY" not in text and le.token not in text and "lease_until" not in clients["dynamodb"].item


def test_the_served_pair_loads_as_the_app_loads_it(world, le, tmp_path):
    from backend import serve
    assert go(world, le)["result"] == "issued"
    pair = world[0]["ssm"].values["/testrobin/staging/ORIGIN_TLS_PAIR"]
    assert serve.tls_files(env={serve.PAIR_ENV: pair}, folder=tmp_path / "tls")


def test_a_second_run_does_nothing_and_a_run_past_the_renewal_time_issues_with_a_new_key(world, le):
    clients, _ = world
    assert go(world, le)["result"] == "issued"
    first = clients["ssm"].values["/testrobin/staging/ORIGIN_TLS_PAIR"]
    account = clients["ssm"].values["/testrobin/staging/ACME_ACCOUNT_KEY"]
    clients["dynamodb"].seed(dict(clients["dynamodb"].record(), failures=1, last_try=cert.iso(T0),
                                  email_igor={"sent": False}))
    again = go(world, le, "r2")
    assert again["result"] == "nothing to do" and le.orders == 1
    kept = clients["dynamodb"].record()   # a run with nothing to do does not end an incident; only a success does
    assert kept["failures"] == 1 and kept["email_igor"] == {"sent": False}
    assert clients["ssm"].values["/testrobin/staging/ORIGIN_TLS_PAIR"] == first
    le.authz_status, le.order_status = "pending", "pending"
    late = datetime.datetime.now(UTC) + days(61)
    assert go(world, le, "r3", now=late)["result"] == "issued" and le.orders == 2
    second = clients["ssm"].values["/testrobin/staging/ORIGIN_TLS_PAIR"]
    assert cert.split_pair(second)[0] != cert.split_pair(first)[0]                 # a new key with every certificate
    assert clients["ssm"].values["/testrobin/staging/ACME_ACCOUNT_KEY"] == account  # the account key is never replaced


def test_renewal_information_that_comes_first_decides(world, le):
    clients, _ = world
    assert go(world, le)["result"] == "issued"
    now = datetime.datetime.now(UTC)
    le.ari = (now + days(10), now + days(10) + datetime.timedelta(seconds=1))
    le.authz_status, le.order_status = "pending", "pending"
    assert go(world, le, "r2", now=now + days(9))["result"] == "nothing to do"
    record = clients["dynamodb"].record()
    assert record["next_renewal_source"] == "renewal information"
    assert go(world, le, "r3", now=now + days(11))["result"] == "issued"


def test_production_keeps_its_own_parameters(world, le):
    clients, _ = world
    assert go(world, le, mode="production")["result"] == "issued"
    assert sorted(clients["ssm"].values) == ["/testrobin/ACME_ACCOUNT_KEY", "/testrobin/ORIGIN_TLS_PAIR"]


@pytest.mark.parametrize("fault, said, ordered", [
    ({"invalid"}, "ValidationError", True),
    ({"never_valid"}, "TimeoutError", True),
    ({"no_dns"}, "offers no DNS challenge", True),
    ({"other_name"}, "Said: the certificate is not for app.testrobin.ai", True),
    ({"long_chain"}, "above the parameter's 8192", True),
    ({"lose", "/order"}, "", True),
    ({"lose", "/chall/1"}, "", True),
    ({"lose", "/directory"}, "", False),
])
def test_a_failed_try_stores_nothing_removes_the_challenge_and_is_recorded(world, le, fault, said, ordered, monkeypatch):
    clients, _ = world
    monkeypatch.setattr(cert, "ORDER_SECONDS", 3)
    le.fault = fault
    result = go(world, le)
    assert result["result"].startswith("failed: ") and said in result["result"], result
    assert "/testrobin/staging/ORIGIN_TLS_PAIR" not in clients["ssm"].values
    assert clients["route53"].txt is None
    record = clients["dynamodb"].record()
    assert record["failures"] == 1 and record["last_ordered"] is ordered and "email_igor" not in record
    assert le.token not in json.dumps(record) and "127.0.0.1" not in json.dumps(record)   # no library's text
    assert "lease_until" not in clients["dynamodb"].item
    wait = cert.waits(record, cert.parse(record["last_try"]))
    assert wait == (cert.WAIT_ORDER if ordered else cert.WAIT_NO_ORDER) and "attempt" not in record


def test_a_record_that_never_gets_in_sync_fails_before_the_challenge_is_answered(world, le, monkeypatch):
    clients, _ = world
    clients["route53"].never_in_sync = True
    clock = iter(range(0, 100000, 30))
    monkeypatch.setattr(cert.time, "monotonic", lambda: next(clock))
    result = go(world, le)
    assert result["result"] == "failed: Said: Route 53 did not report the challenge record in sync within 120 s"
    assert "/chall/1" not in le.requests and clients["route53"].txt is None


def test_the_second_failure_in_a_row_says_igor_is_to_be_emailed_once_and_a_success_ends_it(world, le, monkeypatch):
    clients, _ = world
    monkeypatch.setattr(cert, "ORDER_SECONDS", 3)
    le.fault = {"invalid"}
    start = datetime.datetime.now(UTC)
    assert go(world, le, "r1", now=start)["email_igor"] is False
    le.authz_status = "pending"
    second = go(world, le, "r2", now=start + days(1))
    assert second["failures"] == 2 and second["email_igor"] is True
    told = clients["dynamodb"].record()["email_igor"]
    assert told == {"since": cert.iso(start + days(1)), "why": "2 failed renewals in a row", "sent": False}
    le.authz_status = "pending"
    go(world, le, "r3", now=start + days(2))
    assert clients["dynamodb"].record()["email_igor"] == told and clients["dynamodb"].record()["failures"] == 3
    le.fault, le.authz_status = set(), "pending"
    assert go(world, le, "r4", now=start + days(3))["result"] == "issued"
    record = clients["dynamodb"].record()
    assert record["failures"] == 0 and "email_igor" not in record and "retry_after" not in record


def test_a_pair_that_cannot_be_stored_is_a_failed_try(world, le):
    clients, _ = world
    clients["ssm"].fail_put = "/testrobin/staging/ORIGIN_TLS_PAIR"
    result = go(world, le)
    assert "AccessDeniedException" in result["result"] and clients["dynamodb"].record()["failures"] == 1
    assert clients["route53"].txt is None


def test_a_pair_without_its_account_key_is_unknown(world, le):
    clients, _ = world
    assert go(world, le)["result"] == "issued"
    del clients["ssm"].values["/testrobin/staging/ACME_ACCOUNT_KEY"]
    result = go(world, le, "r2")
    assert "exists but /testrobin/staging/ACME_ACCOUNT_KEY does not" in result["result"] and le.orders == 1


# --- more cases ------------------------------------------------------------------------

PAIR_NAME, ACCOUNT_NAME = "/testrobin/staging/ORIGIN_TLS_PAIR", "/testrobin/staging/ACME_ACCOUNT_KEY"


def test_a_renewal_that_cannot_reach_lets_encrypt_is_a_recorded_failure_and_keeps_the_incident(world, le):
    clients, _ = world
    assert go(world, le)["result"] == "issued"
    le.fault = {"down", "/directory"}
    due = datetime.datetime.now(UTC) + days(80)   # ten days left
    result = go(world, le, "r2", now=due)
    assert result == {"result": "failed: ConnectionError", "failures": 1, "email_igor": True}
    record = clients["dynamodb"].record()
    assert record["failures"] == 1 and record["last_ordered"] is False and record["last_try"] == cert.iso(due)
    assert record["email_igor"]["why"] == "a failed renewal with less than 14 days left"
    assert "lease_until" not in clients["dynamodb"].item and le.orders == 1


class Refused(Exception):
    """A service's refusal as botocore gives it: the code apart from a message that can carry any value."""

    def __init__(self, code, message):
        super().__init__(f"An error occurred ({code}): {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


def test_a_failure_while_deleting_a_leftover_record_is_recorded_without_its_text(world, capsys):
    clients, aws = world
    clients["route53"].txt = ['"left-behind-value"']

    def refuse(**kw):
        raise Refused("InvalidChangeBatch", 'tried to delete "left-behind-value" but it was not found')
    clients["route53"].change_resource_record_sets = refuse
    result = cert.run("staging", aws, "r1", now=T0, make_client=no_client)
    assert result == {"result": "failed: Refused (InvalidChangeBatch)", "failures": 1, "email_igor": False}
    assert "left-behind" not in json.dumps(clients["dynamodb"].record()) + json.dumps(result) + capsys.readouterr().out
    assert "lease_until" not in clients["dynamodb"].item and clients["ssm"].puts == []


def test_an_early_failure_does_not_keep_the_function_from_trying_again(world, le):   # sequence A
    clients, _ = world
    listing = clients["route53"].list_resource_record_sets

    def down(**kw):
        raise Refused("ServiceUnavailable", "try later")
    clients["route53"].list_resource_record_sets = down
    start = datetime.datetime.now(UTC)
    first = go(world, le, "r1", now=start)
    assert first["result"] == "failed: Refused (ServiceUnavailable)"
    record = clients["dynamodb"].record()
    assert record["last_try"] == cert.iso(start) and record["retry_after"] == cert.iso(start + datetime.timedelta(hours=12))
    clients["route53"].list_resource_record_sets = listing
    assert go(world, le, "r2", now=start + datetime.timedelta(hours=11))["result"].startswith("waiting after a failure")
    assert go(world, le, "r3", now=start + datetime.timedelta(hours=13))["result"] == "issued" and le.orders == 1


def test_a_later_small_failure_does_not_shorten_the_days_wait_after_an_order(world, le, monkeypatch):   # sequence B
    clients, _ = world
    monkeypatch.setattr(cert, "ORDER_SECONDS", 3)
    le.fault = {"invalid"}
    start = datetime.datetime.now(UTC)
    assert go(world, le, "r1", now=start)["result"] == "failed: ValidationError" and le.orders == 1
    le.fault, le.authz_status = set(), "pending"
    listing = clients["route53"].list_resource_record_sets

    def down(**kw):
        raise Refused("ServiceUnavailable", "try later")
    clients["route53"].list_resource_record_sets = down
    half = start + datetime.timedelta(hours=12)
    assert go(world, le, "r2", now=half)["result"] == "failed: Refused (ServiceUnavailable)"
    clients["route53"].list_resource_record_sets = listing
    record = clients["dynamodb"].record()
    assert record["retry_after"] == cert.iso(start + days(1)) and record["failures"] == 2   # the day stands
    assert go(world, le, "r3", now=half + datetime.timedelta(minutes=1))["result"].startswith("waiting")
    assert go(world, le, "r4", now=start + datetime.timedelta(hours=23))["result"].startswith("waiting")
    assert le.orders == 1
    assert go(world, le, "r5", now=start + days(1) + datetime.timedelta(seconds=1))["result"] == "issued"
    assert le.orders == 2


def test_an_open_try_followed_by_a_cleanup_failure_still_holds_its_day(world, le):   # the two together
    clients, _ = world
    start = datetime.datetime.now(UTC)
    clients["dynamodb"].seed({"attempt": {"at": cert.iso(start)}, "mode": "staging"})
    listing = clients["route53"].list_resource_record_sets

    def down(**kw):
        raise Refused("ServiceUnavailable", "try later")
    clients["route53"].list_resource_record_sets = down
    second = go(world, le, "r2", now=start + datetime.timedelta(hours=12))
    assert second["result"] == "failed: Refused (ServiceUnavailable)" and second["failures"] == 2
    record = clients["dynamodb"].record()
    assert "attempt" not in record and record["retry_after"] == cert.iso(start + days(1))
    clients["route53"].list_resource_record_sets = listing
    assert go(world, le, "r3", now=start + datetime.timedelta(hours=23))["result"].startswith("waiting")
    assert go(world, le, "r4", now=start + days(1) + datetime.timedelta(seconds=1))["result"] == "issued"
    assert le.orders == 1


def test_another_librarys_runtime_error_is_named_by_its_type_alone(world):
    clients, aws = world

    def broken(directory, account):
        raise RuntimeError("sentinel-value-from-a-library")
    result = cert.run("staging", aws, "r1", now=T0, make_client=broken)
    assert result["result"] == "failed: RuntimeError"
    assert "sentinel" not in json.dumps(clients["dynamodb"].record()) and "sentinel" not in json.dumps(result)


def test_the_handler_logs_only_an_errors_type_if_the_run_ever_raises(monkeypatch, capsys):
    import sys
    import types
    boto3 = types.SimpleNamespace(client=lambda name, config=None: object())
    monkeypatch.setitem(sys.modules, "boto3", boto3)
    monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.config", types.SimpleNamespace(Config=lambda **kw: None))
    for name, value in (("CERT_MODE", "staging"), ("LIFECYCLE_TABLE", "t"), ("HOSTED_ZONE_ID", "Z1")):
        monkeypatch.setenv(name, value)

    def explode(*args, **kw):
        raise ValueError("sentinel-in-an-escaped-error")
    monkeypatch.setattr(cert, "run", explode)
    result = cert.handler({}, types.SimpleNamespace(aws_request_id="r1"))
    assert result == {"result": "failed: ValueError outside the run's boundary"}
    assert "sentinel" not in capsys.readouterr().out


def test_the_try_is_on_record_before_the_order_and_a_failed_last_write_does_not_allow_a_second_order(world, le, monkeypatch):
    clients, _ = world
    monkeypatch.setattr(cert, "ORDER_SECONDS", 3)
    le.fault = {"invalid"}
    clients["dynamodb"].fail = {"final"}
    start = datetime.datetime.now(UTC)
    first = go(world, le, "r1", now=start)
    assert first["result"] == "failed: ValidationError" and first["record_written"] is False
    kind, written = clients["dynamodb"].saves[0]
    assert kind == "attempt" and written["staging"]["attempt"] == {"at": cert.iso(start)} and len(clients["dynamodb"].saves) == 1
    clients["dynamodb"].fail = set()
    le.authz_status = "pending"
    later = start + datetime.timedelta(seconds=cert.LEASE_SECONDS + 12 * 3600)   # the lease has ended by itself
    second = go(world, le, "r2", now=later)
    assert second["result"].startswith("waiting after a failure") and le.orders == 1
    record = clients["dynamodb"].record()
    assert record["failures"] == 1 and record["last_ordered"] is True and "attempt" not in record
    assert record["result"] == "failed: a try whose outcome was never recorded"
    le.fault = set()
    assert go(world, le, "r3", now=start + days(1) + datetime.timedelta(seconds=1))["result"] == "issued"


def test_no_order_is_made_when_the_try_cannot_be_put_on_record(world, le):
    clients, _ = world
    clients["dynamodb"].fail = {"save"}
    result = go(world, le)
    assert "the try could not be put on record, so no order was made" in result["result"]
    assert le.orders == 0 and PAIR_NAME not in clients["ssm"].values and clients["route53"].changes == []


def test_a_record_that_cannot_be_read_is_left_as_it_is_and_only_the_lease_is_given_back(world):
    clients, aws = world
    before = {"failures": 2, "last_try": cert.iso(T0), "last_ordered": True,
              "email_igor": {"since": cert.iso(T0), "why": "2 failed renewals in a row", "sent": False}}
    clients["dynamodb"].seed(before)
    clients["dynamodb"].fail = {"read"}
    result = cert.run("staging", aws, "r1", now=T0 + days(2), make_client=no_client)
    assert result == {"result": "unknown: the record could not be read (AccessDeniedException)"}
    clients["dynamodb"].fail = set()
    assert clients["dynamodb"].record() == before and clients["dynamodb"].saves == []
    assert "lease_until" not in clients["dynamodb"].item and clients["route53"].changes == []


@pytest.mark.parametrize("which", ["a key that does not parse", "another key"])
def test_a_stored_key_that_does_not_belong_to_its_certificate_is_unknown_and_not_replaced(world, le, which):
    clients, _ = world
    assert go(world, le)["result"] == "issued"
    key, chain = cert.split_pair(clients["ssm"].values[PAIR_NAME])
    bad = "-----BEGIN PRIVATE KEY-----\nbm90IGEga2V5\n-----END PRIVATE KEY-----\n" if which.endswith("parse") else cert.new_key_pem()
    clients["ssm"].values[PAIR_NAME] = bad + chain
    result = go(world, le, "r2")
    assert result["result"].startswith(f"unknown: {PAIR_NAME} holds something that is not a usable pair")
    assert "bm90IGEga2V5" not in result["result"]
    assert clients["ssm"].values[PAIR_NAME] == bad + chain and le.orders == 1
    from backend import serve
    with pytest.raises(SystemExit):   # the app refuses the same value
        serve.tls_files(env={serve.PAIR_ENV: bad + chain})


def test_each_mode_keeps_its_own_failures_and_incident(world, le, monkeypatch):
    clients, _ = world
    monkeypatch.setattr(cert, "ORDER_SECONDS", 3)
    le.fault = {"invalid"}
    start = datetime.datetime.now(UTC)
    assert go(world, le, "r1", mode="staging", now=start)["failures"] == 1
    le.fault, le.authz_status = set(), "pending"
    soon = start + datetime.timedelta(minutes=5)
    assert go(world, le, "r2", mode="production", now=soon)["result"] == "issued"   # staging's wait does not hold it
    assert clients["dynamodb"].record("staging")["failures"] == 1
    clients["dynamodb"].seed({**clients["dynamodb"].record("production"), "failures": 2, "email_igor": {"sent": False}},
                             mode="production")
    le.authz_status, le.order_status = "pending", "pending"
    assert go(world, le, "r3", mode="staging", now=start + days(2))["result"] == "issued"
    assert clients["dynamodb"].record("production")["email_igor"] == {"sent": False}   # staging's success ends nothing there
