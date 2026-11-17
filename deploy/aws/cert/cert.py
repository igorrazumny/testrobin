"""REQ-594 clause 6: the certificate the app serves to CloudFront, issued and renewed by itself.

Plan: the step 2 cert plan, revision 1, sections 2 to 4 and 8. An AWS Lambda function
(Python 3.13), run every 12 hours. It keeps one Let's Encrypt certificate for app.testrobin.ai in SSM, as one value:
the new key followed by the chain exactly as Let's Encrypt returns it (ORIGIN_TLS_PAIR, which backend/serve.py loads).

- An explicit mode. CERT_MODE is `staging` or `production`; anything else stops the function at start. In staging it
  talks to Let's Encrypt's staging service and keeps its pair and its account key under /testrobin/staging/, which no
  deploy reads.
- One run at a time: a lease in the item `cert` of the lifecycle table, taken with a conditional write. A run that
  finds another's lease ends at once.
- When it renews: with no stored pair; when Let's Encrypt's renewal information says the time has come; or when
  less than a third of the certificate's own lifetime remains, whichever is first. A stored pair that cannot be read
  or parsed is unknown, never absent: the run records it and orders nothing.
- The DNS challenge is the TXT record _acme-challenge.app.testrobin.ai: written, waited for until Route 53 reports
  the change in sync, and deleted afterwards, also after a failure. A leftover record is deleted before anything else.
- After a failure the next try waits: 12 hours when no order was made, a day when one was, so there is never more
  than one failed order a day, far below Let's Encrypt's limits.
- A pair above the parameter tier's limit is refused and said; a shortened chain is never stored.
- The record in the item: the mode, the stored certificate's serial, start and end, the next renewal time and its
  source, the last try, its result and the failures in a row. From the second failure in a row, and always once less
  than 14 days remain, it says the administrator is to be emailed, once per incident. No channel exists yet (plan section 8), so
  the record says the email was not sent. No key material and no challenge value is recorded or logged.

The Lambda runtime provides boto3; `acme` and what it needs are bundled (deploy/aws/cert/requirements.txt). Both are
imported only where they are used, so the rules below can be tested without either.
"""
import datetime
import json
import os
import time

NAME = "app.testrobin.ai"
CHALLENGE = f"_acme-challenge.{NAME}."
MODE_ENV, TABLE_ENV, ZONE_ENV = "CERT_MODE", "LIFECYCLE_TABLE", "HOSTED_ZONE_ID"
DIRECTORIES = {"staging": "https://acme-staging-v02.api.letsencrypt.org/directory",
               "production": "https://acme-v02.api.letsencrypt.org/directory"}
PREFIXES = {"staging": "/testrobin/staging/", "production": "/testrobin/"}
PAIR, ACCOUNT = "ORIGIN_TLS_PAIR", "ACME_ACCOUNT_KEY"
KEY = {"pk": {"S": "cert"}}
PAIR_LIMIT = 8192                # characters an advanced-tier parameter holds
LEASE_SECONDS = 15 * 60          # longer than the function's timeout, so a run that died frees its lease by itself
ORDER_SECONDS = 240              # how long one order may take in all: the challenge's validation and the certificate
SYNC_SECONDS = 120               # how long Route 53 may take to report the challenge record in sync
WAIT_NO_ORDER = 12 * 3600        # after a failure before any order was made
WAIT_ORDER = 24 * 3600           # after a failed order
REPORT_DAYS = 14                 # with less left, the administrator is told whatever the failure count
USER_AGENT = "testrobin-cert/1.0"
UTC = datetime.timezone.utc


def settings(env=None):
    """(mode, table, zone). A mode other than staging or production, or a missing name, stops the function."""
    env = os.environ if env is None else env
    mode = env.get(MODE_ENV)
    if mode not in DIRECTORIES:
        raise RuntimeError(f"{MODE_ENV} must be staging or production, not {mode!r} (REQ-594)")
    for name in (TABLE_ENV, ZONE_ENV):
        if not env.get(name):
            raise RuntimeError(f"{name} is not set (REQ-594)")
    return mode, env[TABLE_ENV], env[ZONE_ENV]


class Unknown(Exception):
    """Something this run had to know could not be read: it decides nothing and orders nothing."""


class Failed(Exception):
    """A try that failed, with whether an order had been made."""

    def __init__(self, cause, ordered):
        super().__init__(cause)
        self.ordered = ordered


def iso(moment):
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text):
    return datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


# --- the rules, without AWS or ACME ---------------------------------------------------------------------------------

def renewal(not_before, not_after, suggested=None):
    """(when to renew, why): the renewal information's time, or a third of the lifetime left, whichever is first."""
    third = not_after - (not_after - not_before) / 3
    if suggested is not None and suggested <= third:
        return suggested, "renewal information"
    return third, "a third of the lifetime left"


def waits(record, now):
    """Seconds this run must still wait after the last failed try, 0 when it may go on."""
    if not record.get("failures"):
        return 0
    last = parse(record["last_try"])
    pause = WAIT_ORDER if record.get("last_ordered") else WAIT_NO_ORDER
    return max(0, int((last + datetime.timedelta(seconds=pause) - now).total_seconds()))


def report(record, now):
    """Whether the administrator is to be told, and why: two failures in a row, or a failure with less than 14 days left."""
    failures = record.get("failures", 0)
    if not failures:
        return None
    if failures >= 2:
        return f"{failures} failed renewals in a row"
    if record.get("not_after") and parse(record["not_after"]) - now < datetime.timedelta(days=REPORT_DAYS):
        return f"a failed renewal with less than {REPORT_DAYS} days left"
    return None


def split_pair(pair):
    """(key PEM, chain PEM) of a stored value; ValueError when it is not a key followed by certificates."""
    marker = "-----BEGIN CERTIFICATE-----"
    at = pair.find(marker)
    if at <= 0 or "PRIVATE KEY-----" not in pair[:at]:
        raise ValueError("not a key followed by a certificate chain")
    return pair[:at], pair[at:]


# --- AWS ------------------------------------------------------------------------------------------------------------

class Aws:
    """The three services, each call bounded. `clients` maps a service name to a boto3 client (tests pass their own)."""

    def __init__(self, table, zone, clients):
        self.table, self.zone, self.c = table, zone, clients

    @staticmethod
    def code(exc):
        answer = getattr(exc, "response", None)
        return (answer.get("Error", {}).get("Code") if isinstance(answer, dict) else None) or type(exc).__name__

    def lease(self, owner, now):
        """True when this run now holds the lease; False when another run does."""
        stamp = int(now.timestamp())
        try:
            self.c["dynamodb"].update_item(
                TableName=self.table, Key=KEY, UpdateExpression="SET lease_until = :until, lease_owner = :me",
                ConditionExpression="attribute_not_exists(lease_until) OR lease_until < :now",
                ExpressionAttributeValues={":until": {"N": str(stamp + LEASE_SECONDS)}, ":me": {"S": owner},
                                           ":now": {"N": str(stamp)}})
        except Exception as exc:  # noqa: BLE001 - told apart by the service's code
            if self.code(exc) == "ConditionalCheckFailedException":
                return False
            raise Unknown(f"the lease could not be taken ({self.code(exc)})") from None
        return True

    def record(self):
        try:
            item = self.c["dynamodb"].get_item(TableName=self.table, Key=KEY, ConsistentRead=True).get("Item") or {}
        except Exception as exc:  # noqa: BLE001
            raise Unknown(f"the record could not be read ({self.code(exc)})") from None
        return json.loads(item["record"]["S"]) if "record" in item else {}

    def finish(self, owner, record):
        """Write the record and give the lease back, only while this run still holds it."""
        self.c["dynamodb"].update_item(
            TableName=self.table, Key=KEY, UpdateExpression="SET #r = :record REMOVE lease_until, lease_owner",
            ConditionExpression="lease_owner = :me", ExpressionAttributeNames={"#r": "record"},
            ExpressionAttributeValues={":record": {"S": json.dumps(record, sort_keys=True)}, ":me": {"S": owner}})

    def parameter(self, name):
        """A parameter's value, or None only when SSM says it does not exist."""
        try:
            return self.c["ssm"].get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
        except Exception as exc:  # noqa: BLE001
            if self.code(exc) == "ParameterNotFound":
                return None
            raise Unknown(f"{name} could not be read ({self.code(exc)})") from None

    def store(self, name, value, overwrite):
        self.c["ssm"].put_parameter(Name=name, Value=value, Type="SecureString", Tier="Advanced", Overwrite=overwrite)

    def challenge_values(self):
        """The TXT values now at the challenge name (an empty list when there is no record)."""
        sets = self.c["route53"].list_resource_record_sets(
            HostedZoneId=self.zone, StartRecordName=CHALLENGE, StartRecordType="TXT", MaxItems="1")
        for rrset in sets.get("ResourceRecordSets", []):
            if rrset["Name"] == CHALLENGE and rrset["Type"] == "TXT":
                return [r["Value"] for r in rrset["ResourceRecords"]]
        return []

    def change(self, action, values):
        """UPSERT or DELETE the challenge record; returns Route 53's change id."""
        batch = {"Changes": [{"Action": action, "ResourceRecordSet": {
            "Name": CHALLENGE, "Type": "TXT", "TTL": 60, "ResourceRecords": [{"Value": v} for v in values]}}]}
        return self.c["route53"].change_resource_record_sets(HostedZoneId=self.zone, ChangeBatch=batch)["ChangeInfo"]["Id"]

    def in_sync(self, change_id):
        end = time.monotonic() + SYNC_SECONDS
        while time.monotonic() < end:
            if self.c["route53"].get_change(Id=change_id)["ChangeInfo"]["Status"] == "INSYNC":
                return
            time.sleep(5)
        raise RuntimeError(f"Route 53 did not report the challenge record in sync within {SYNC_SECONDS} s")

    def clear_challenge(self):
        """Delete the challenge record if there is one; True when one was deleted."""
        values = self.challenge_values()
        if values:
            self.change("DELETE", values)
        return bool(values)


# --- ACME -----------------------------------------------------------------------------------------------------------

def leaf_of(chain_pem):
    from cryptography import x509
    return x509.load_pem_x509_certificate(chain_pem.encode())


def acme_client(directory, account_pem):
    """An ACME client for the account whose key this is, registering the account when it is new. No contact address."""
    import josepy
    from acme import client, messages
    from cryptography.hazmat.primitives import serialization
    key = josepy.JWKEC(key=serialization.load_pem_private_key(account_pem.encode(), password=None))
    net = client.ClientNetwork(key, alg=josepy.ES256, user_agent=USER_AGENT, timeout=20)
    acme = client.ClientV2(client.ClientV2.get_directory(directory, net), net)
    try:
        net.account = acme.new_account(messages.NewRegistration.from_data(terms_of_service_agreed=True))
    except Exception as exc:  # noqa: BLE001 - an account that exists answers with its address
        location = getattr(exc, "location", None)
        if not location:
            raise
        net.account = messages.RegistrationResource(uri=location, body=messages.Registration())
    return acme


def new_key_pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    return ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()


def order(acme, aws, state):
    """One order, start to finish: the pair (key, then chain). The challenge record is deleted on every way out.
    `state["ordered"]` turns true as soon as Let's Encrypt has been asked for an order."""
    from acme import challenges, crypto_util
    key_pem = new_key_pem()
    csr = crypto_util.make_csr(key_pem.encode(), [NAME])
    state["ordered"] = True
    orderr = acme.new_order(csr)
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=ORDER_SECONDS)
    try:
        for authz in orderr.authorizations:
            if authz.body.status.name == "valid":   # Let's Encrypt may reuse a recent validation
                continue
            dns = [c for c in authz.body.challenges if isinstance(c.chall, challenges.DNS01)]
            if not dns:
                raise RuntimeError("the order offers no DNS challenge")
            response, validation = dns[0].response_and_validation(acme.net.key)
            aws.in_sync(aws.change("UPSERT", [f'"{validation}"']))
            acme.answer_challenge(dns[0], response)
        chain = acme.finalize_order(acme.poll_authorizations(orderr, deadline), deadline).fullchain_pem
    finally:
        aws.clear_challenge()
    check(key_pem, chain)
    return key_pem + chain


def check(key_pem, chain_pem):
    """The chain's first certificate is for the name and belongs to the key; otherwise nothing is stored."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    leaf = leaf_of(chain_pem)
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    if NAME not in names:
        raise RuntimeError(f"the certificate is not for {NAME}")
    public = serialization.load_pem_private_key(key_pem.encode(), password=None).public_key()
    spki = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    if public.public_bytes(*spki) != leaf.public_key().public_bytes(*spki):
        raise RuntimeError("the certificate does not belong to the new key")


def describe(chain_pem):
    leaf = leaf_of(chain_pem)
    return {"serial": format(leaf.serial_number, "x"), "not_before": iso(leaf.not_valid_before_utc),
            "not_after": iso(leaf.not_valid_after_utc)}


def suggested_time(acme, chain_pem):
    """Let's Encrypt's suggested renewal time for the stored certificate, or None when it gives none."""
    try:
        moment, _ = acme.renewal_time(chain_pem.encode())
    except Exception:  # noqa: BLE001 - renewal information is advice; without it the lifetime rule decides
        return None
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def cause_of(exc):
    """What the record says of a failed try: the error's type, a service's or Let's Encrypt's own code, and the
    text only of this module's own errors. Another library's text is left out: it can carry a challenge's value."""
    said = type(exc).__name__
    answer = getattr(exc, "response", None)
    code = answer.get("Error", {}).get("Code") if isinstance(answer, dict) else getattr(exc, "code", None)
    if isinstance(code, str) and code:
        said += f" ({code})"
    if type(exc) is RuntimeError:
        said += f": {str(exc)[:300]}"
    return said


# --- one run --------------------------------------------------------------------------------------------------------

def run(mode, aws, owner, now=None, directory=None, make_client=acme_client):
    """One run. Returns what it did, for the log and the caller; raises nothing a caller must handle."""
    now = now or datetime.datetime.now(UTC)
    directory = directory or DIRECTORIES[mode]
    pair_name, account_name = PREFIXES[mode] + PAIR, PREFIXES[mode] + ACCOUNT
    try:
        if not aws.lease(owner, now):
            return {"result": "another run holds the lease"}
    except Unknown as exc:
        return {"result": f"unknown: {exc}"}
    record, state = {}, {"ordered": False}
    try:
        record = dict(aws.record(), mode=mode)
        if aws.clear_challenge():
            record["leftover_challenge_deleted"] = iso(now)
        pair = aws.parameter(pair_name)
        stored = None
        if pair is not None:
            try:
                stored = split_pair(pair)[1]
                record.update(describe(stored))
            except ValueError as exc:
                raise Unknown(f"{pair_name} holds something that is not a pair ({exc})") from None
        wait = waits(record, now)
        account = aws.parameter(account_name)
        acme = None
        if stored is not None:
            if account is None:
                raise Unknown(f"{pair_name} exists but {account_name} does not")
            acme = make_client(directory, account)
            leaf = leaf_of(stored)
            when, why = renewal(leaf.not_valid_before_utc, leaf.not_valid_after_utc, suggested_time(acme, stored))
            record.update(next_renewal=iso(when), next_renewal_source=why)
            if now < when:
                record.update(result="nothing to do", checked=iso(now))   # failures stay until a try succeeds
                return {"result": "nothing to do", "next_renewal": record["next_renewal"]}
        if wait:
            return {"result": f"waiting after a failure, {wait} s more"}
        record["last_try"] = iso(now)
        try:
            if account is None:
                account = new_key_pem()
                aws.store(account_name, account, overwrite=False)   # made once, never replaced
            acme = acme or make_client(directory, account)
            new_pair = order(acme, aws, state)
            if len(new_pair) > PAIR_LIMIT:
                raise RuntimeError(f"the pair is {len(new_pair)} characters, above the parameter's {PAIR_LIMIT}; "
                                   f"not stored, and no shortened chain is stored instead")
            aws.store(pair_name, new_pair, overwrite=True)
        except Unknown:
            raise
        except Exception as exc:  # noqa: BLE001 - every failed try is recorded with its cause
            raise Failed(cause_of(exc), state["ordered"]) from None
        chain = split_pair(new_pair)[1]
        leaf = leaf_of(chain)
        when, why = renewal(leaf.not_valid_before_utc, leaf.not_valid_after_utc)
        record.update(describe(chain), next_renewal=iso(when), next_renewal_source=why, result="issued",
                      issued=iso(now), failures=0, last_ordered=False)
        record.pop("email_igor", None)
        return {"result": "issued", "serial": record["serial"], "not_after": record["not_after"]}
    except Unknown as exc:
        record.update(result=f"unknown: {exc}", checked=iso(now))
        return {"result": record["result"]}
    except Failed as exc:
        record.update(result=f"failed: {exc}", failures=record.get("failures", 0) + 1, last_ordered=exc.ordered)
        reason = report(record, now)
        if reason and not record.get("email_igor"):
            record["email_igor"] = {"since": iso(now), "why": reason, "sent": False}   # no channel yet (plan section 8)
        return {"result": record["result"], "failures": record["failures"], "email_igor": bool(record.get("email_igor"))}
    finally:
        try:
            aws.finish(owner, record)
        except Exception as exc:  # noqa: BLE001 - the lease then ends by itself; the log says the record was not written
            print(json.dumps({"cert": "the record could not be written", "cause": Aws.code(exc)}))


def handler(event, context):
    import boto3                       # provided by the Lambda runtime
    from botocore.config import Config
    mode, table, zone = settings()
    bounded = Config(connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 2})
    aws = Aws(table, zone, {name: boto3.client(name, config=bounded) for name in ("dynamodb", "ssm", "route53")})
    result = run(mode, aws, owner=getattr(context, "aws_request_id", None) or "manual")
    print(json.dumps({"cert": result, "mode": mode}))
    return result


MODE = settings()[0] if os.environ.get("AWS_LAMBDA_FUNCTION_NAME") else None   # at start: a wrong mode stops the function
