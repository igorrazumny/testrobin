"""REQ-594 clause 6 (the parked measurement plan, revision 4, section 12): the pilot's two
resources beside the DNS of measure_parked.py, which loads this file for `--pilot`, `--status` and `--remove`.

  make measure-parked ARGS=--pilot   (after --dns)
      one empty, private S3 bucket named exactly as the measurement name, in us-east-2: it reserves that Host name at
      S3's website endpoint, whose own 404 for a bucket that is no website is the origin's answer in the trials;
      one address of that endpoint, resolved once and written down for the whole run; the endpoint's exact answer for
      the bucket, read and written down; and one CloudFront distribution with the measurement name as its only origin
      (plain HTTP on port 80, good answers not cached, explicit error-caching times, no logging, no alternate name).

The rules are section 10's. The distribution has a caller reference: the same create may be sent again, and after a
lost answer it is found by listing the distributions and matching comment, reference and origin, never by an error's
text. The bucket has no token: one request per send, an unknown outcome stays unknown and is not sent again, and a
bucket of that name for which this run's state holds no create is neither adopted nor deleted. Removal goes stage by
stage from what is confirmed: the distribution disabled, Deployed with Enabled false, deleted with its current ETag
and answering NoSuchDistribution; then the bucket, deleted with the delete acknowledged and S3's own 404 for it. Only
then does measure_parked.py remove the run's DNS.
"""
import http.client
import importlib.util
import json
import re
import socket
import sys
import time
from pathlib import Path

mp = globals().get("mp")                    # measure_parked.py hands itself over when it loads this file
if mp is None:                              # loaded on its own: bring the DNS part in, and be its pilot part
    _spec = importlib.util.spec_from_file_location("measure_parked", Path(__file__).resolve().parent / "measure_parked.py")
    mp = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(mp)
    mp._PILOT = sys.modules.get(__name__)
aws_, Refused, say = mp.aws_, mp.Refused, mp.say

REGION = "us-east-2"
ENDPOINT = f"s3-website.{REGION}.amazonaws.com"      # plain HTTP only; it answers by the Host it is given
EXPECTED = {"status": 404, "code": "NoSuchWebsiteConfiguration", "server": "AmazonS3"}   # a bucket that is no website
CACHING_DISABLED = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"   # CloudFront's managed policy "CachingDisabled"
ERROR_CODES, ERROR_TTL = (404, 502, 503, 504), 10    # every status a trial can meet, with one explicit caching time
CONNECTION_ATTEMPTS, CONNECTION_TIMEOUT = 1, 2       # the pilot's own values; the run's record states them
DEPLOY_SECONDS, DEPLOY_PAUSE = 1500.0, 20.0          # a distribution takes minutes to read Deployed
DIST_ID = re.compile(r"E[A-Z0-9]{8,}")
ACCOUNT = re.compile(r"[0-9]{12}")
PUBLIC_BLOCK = {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}


def account():
    found = aws_.asked("the account", "sts", "get-caller-identity").get("Account")
    if not isinstance(found, str) or not ACCOUNT.fullmatch(found):
        raise Refused("the account's id could not be read")
    return found


# --- the bucket that reserves the Host name -------------------------------------------------------------------------------
def bucket_state(name, owner):
    """'ours' when the bucket is there and this account's, 'absent' on S3's own 404 for it. Anything else (a 403 for a
    bucket of another account, a refusal, no answer) is unreadable: neither ours nor gone."""
    rc, _, err = aws_.aws("s3api", "head-bucket", "--bucket", name, "--expected-bucket-owner", owner, "--output", "json")
    if rc == 0:
        return "ours"
    if aws_.code_of(err, "HeadBucket") == "404":
        return "absent"
    raise Refused(f"the bucket {name} could not be read as this account's or as absent "
                  f"({aws_.code_of(err, 'HeadBucket') or aws_.first_line(err)}); what the state holds about it stands")


def ensure_bucket(state, owner, wall):
    name = state["routing"]["name"].rstrip(".")
    b = state.get("bucket")
    if b is None:
        b = state["bucket"] = {"name": name, "region": REGION, "owner": owner, "creates": [], "delete": None}
        mp.save(state)
    if (b["name"], b["region"], b["owner"]) != (name, REGION, owner):
        raise Refused("the bucket this run wrote down is another than the one it would make now; nothing was changed")
    if b["delete"]:
        raise Refused("the bucket is being removed; finish with --remove")
    seen, waiting = bucket_state(name, owner), mp.open_create(b)
    if seen == "ours" and not b["creates"]:
        raise Refused(f"a bucket named {name} is this account's and this run's state holds no create for it; it is not adopted")
    if seen == "absent":
        if waiting:
            raise Refused(f"UNRESOLVED: a create of the bucket {name} was {mp.sent_ago(waiting, wall)} and the bucket is not there. "
                          "Whether that request still takes effect is not known, so it is not sent again. See OPERATIONS "
                          "(make measure-parked, UNRESOLVED)")
        say(f"creating the bucket {name} in {REGION}")
        waiting = {**mp.stamp(wall), "seen": False}
        b["creates"].append(waiting)            # sent, outcome unknown: on disk before the request
        mp.save(state)
        rc, _, err = mp.aws_once("s3api", "create-bucket", "--bucket", name, "--region", REGION, "--create-bucket-configuration",
                                 f"LocationConstraint={REGION}", "--object-ownership", "BucketOwnerEnforced", "--output", "json")
        if rc == 0:
            waiting["accepted"] = True          # S3 said it made the bucket: kept before any further read can fail
            mp.save(state)
        else:
            say(f"the create's answer settles nothing ({aws_.code_of(err, 'CreateBucket') or aws_.first_line(err)}); the bucket is read")
        if bucket_state(name, owner) != "ours":
            raise Refused(f"after the create the bucket {name} is not there; whether the request still takes effect is not known; "
                          "run --status before anything else")
    if waiting:
        waiting["seen"] = True
        mp.save(state)
    # Its settings: whole documents on this run's own bucket, written and read back.
    block = ",".join(f"{k}=true" for k in PUBLIC_BLOCK)
    rc, _, err = aws_.aws("s3api", "put-public-access-block", "--bucket", name, "--expected-bucket-owner", owner,
                          "--public-access-block-configuration", block, "--output", "json")
    held = aws_.asked("the bucket's public access block", "s3api", "get-public-access-block", "--bucket", name,
                      "--expected-bucket-owner", owner).get("PublicAccessBlockConfiguration")
    where = aws_.asked("the bucket's region", "s3api", "get-bucket-location", "--bucket", name,
                       "--expected-bucket-owner", owner).get("LocationConstraint")
    if held != PUBLIC_BLOCK or where != REGION:
        raise Refused(f"the bucket {name} does not read as private and in {REGION} (public access block {held}, region {where})")
    say(f"the bucket {name} is this account's, in {REGION}, with all public access blocked")


def lookup(name):
    """The IPv4 addresses a name has now, sorted."""
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(name, 80, socket.AF_INET, socket.SOCK_STREAM)})
    except OSError:
        return []


def ensure_endpoint(state, find=lookup):
    """One address of the regional website endpoint, chosen once and kept for the whole run."""
    if not state.get("endpoint"):
        addresses = sorted(find(ENDPOINT))
        if not addresses:
            raise Refused(f"{ENDPOINT} did not resolve to an address")
        state["endpoint"] = {"name": ENDPOINT, "address": addresses[0]}
        mp.save(state)
    say(f"the origin's address for this run is {state['endpoint']['address']} ({ENDPOINT})")
    return state["endpoint"]["address"]


CODE = re.compile(r"<li>Code: ([A-Za-z0-9]+)</li>")
BUCKET = re.compile(r"<li>BucketName: ([a-z0-9.-]+)</li>")


def fetch(address, host, path):
    """One plain HTTP GET to that address with that Host: what the origin itself answers, without CloudFront."""
    conn = http.client.HTTPConnection(address, 80, timeout=10)
    try:
        conn.request("GET", path, headers={"Host": host, "User-Agent": "TestRobin-measure-parked/1 (REQ-594)"})
        answer = conn.getresponse()
        body = answer.read(65536).decode("utf-8", "replace")
        return answer.status, answer.getheader("Server"), body
    except (OSError, http.client.HTTPException) as exc:
        return None, None, type(exc).__name__
    finally:
        conn.close()


def origin_answer(state, get=fetch, path="/"):
    """{"status", "code", "bucket", "server"} of the endpoint's answer for this run's bucket."""
    status, server, body = get(state["endpoint"]["address"], state["bucket"]["name"], path)
    code, bucket = CODE.search(body or ""), BUCKET.search(body or "")
    return {"status": status, "server": server, "code": code.group(1) if code else None, "bucket": bucket.group(1) if bucket else None}


def expected_answer(state):
    return {**EXPECTED, "bucket": state["bucket"]["name"]}


def record_answer(state, get=fetch):
    """The endpoint's exact answer for the bucket, written down before any trial; a trial compares with it."""
    got = origin_answer(state, get)
    if got != expected_answer(state):
        raise Refused(f"the endpoint does not give the answer the plan expects for this bucket: {got}; nothing more was made")
    state["bucket"]["answer"] = got
    mp.save(state)
    say(f"the origin's own answer is written down: {got['status']} {got['code']} from {got['server']}")


# --- the distribution ---------------------------------------------------------------------------------------------------------
def distribution_config(state):
    name = state["routing"]["name"].rstrip(".")
    errors = [{"ErrorCode": code, "ResponsePagePath": "", "ResponseCode": "", "ErrorCachingMinTTL": ERROR_TTL} for code in ERROR_CODES]
    nothing, nobody = {"Quantity": 0}, {"Enabled": False, "Quantity": 0}
    # The whole intent, with every optional feature CloudFront returns named in its inactive form (read from a real
    # configuration on 2026-11-30), so that the actual configuration is compared completely: a feature that is on, a
    # policy that was attached or a second behaviour is a difference, not an addition.
    return {
        "CacheBehaviors": dict(nothing), "OriginGroups": dict(nothing), "ContinuousDeploymentPolicyId": "", "Staging": False,
        "CallerReference": f"testrobin-measure-parked-{state['run']}",
        "Comment": f"REQ-594 measure-parked {state['run']}: disposable", "Enabled": True, "PriceClass": "PriceClass_100",
        "Aliases": {"Quantity": 0}, "DefaultRootObject": "", "HttpVersion": "http2", "IsIPV6Enabled": True, "WebACLId": "",
        "Origins": {"Quantity": 1, "Items": [{
            "Id": "measure", "DomainName": name, "OriginPath": "", "CustomHeaders": {"Quantity": 0},
            "CustomOriginConfig": {"HTTPPort": 80, "HTTPSPort": 443, "OriginProtocolPolicy": "http-only",
                                   "OriginSslProtocols": {"Quantity": 1, "Items": ["TLSv1.2"]},
                                   "OriginReadTimeout": 30, "OriginKeepaliveTimeout": 5},
            "ConnectionAttempts": CONNECTION_ATTEMPTS, "ConnectionTimeout": CONNECTION_TIMEOUT,
            "OriginShield": {"Enabled": False}, "OriginAccessControlId": ""}]},
        "DefaultCacheBehavior": {"TargetOriginId": "measure", "ViewerProtocolPolicy": "allow-all", "Compress": False,
                                 "CachePolicyId": CACHING_DISABLED, "SmoothStreaming": False, "FieldLevelEncryptionId": "",
                                 "TrustedSigners": dict(nobody), "TrustedKeyGroups": dict(nobody),
                                 "LambdaFunctionAssociations": dict(nothing), "FunctionAssociations": dict(nothing),
                                 "GrpcConfig": {"Enabled": False},
                                 "AllowedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"],
                                                    "CachedMethods": {"Quantity": 2, "Items": ["GET", "HEAD"]}}},
        "CustomErrorResponses": {"Quantity": len(errors), "Items": errors},
        "Logging": {"Enabled": False, "IncludeCookies": False, "Bucket": "", "Prefix": ""},
        "ViewerCertificate": {"CloudFrontDefaultCertificate": True},
        "Restrictions": {"GeoRestriction": {"RestrictionType": "none", "Quantity": 0}}}


def read_config(dist):
    """(configuration, ETag) of that distribution, or (None, None) on CloudFront's own NoSuchDistribution for it."""
    rc, out, err = aws_.aws("cloudfront", "get-distribution-config", "--id", dist, "--output", "json")
    if rc != 0:
        if aws_.code_of(err, "GetDistributionConfig") == "NoSuchDistribution":
            return None, None
        raise Refused(f"the distribution {dist} could not be read ({aws_.code_of(err, 'GetDistributionConfig') or aws_.first_line(err)})")
    try:
        answer = json.loads(out)
        config, etag = answer["DistributionConfig"], answer["ETag"]
    except (ValueError, KeyError, TypeError):
        raise Refused(f"the distribution {dist}'s configuration did not read as a configuration with its ETag")
    if not isinstance(config, dict) or not isinstance(etag, str) or not etag:
        raise Refused(f"the distribution {dist}'s configuration did not read as a configuration with its ETag")
    return config, etag


# The only keys the actual configuration may hold beyond the intent, each with the values that change nothing here:
# what CloudFront reports about its own default certificate, which this pilot's plain-HTTP origin never meets.
HARMLESS = {"config.ViewerCertificate.CertificateSource": ("cloudfront",),
            "config.ViewerCertificate.SSLSupportMethod": ("vip", "sni-only"),
            "config.ViewerCertificate.MinimumProtocolVersion": ("TLSv1", "TLSv1.2_2021")}


# Lists whose order CloudFront decides and that mean a set: it gives the methods back as HEAD, GET whatever order they
# were sent in (seen on the first live run, 2026-12-01: the distribution was as intended and the comparison refused it).
# Everywhere else a list's order is part of the configuration.
UNORDERED = ("config.DefaultCacheBehavior.AllowedMethods.Items", "config.DefaultCacheBehavior.AllowedMethods.CachedMethods.Items")


def differences(actual, wanted, path="config"):
    """Where the distribution's actual configuration is not what this run wrote down, as a list of paths (empty: it is
    the intent). The comparison is complete: every key the intent names must hold the intended value and type, a list
    the same members in the same order, and a key the intent does not name is a difference too, at any value, unless
    it is an empty Items list beside a Quantity of 0 or one of HARMLESS at one of its listed values (An attached origin request policy, Origin Shield switched on and a second cache behaviour
    all passed as additions)."""
    if isinstance(wanted, dict):
        if not isinstance(actual, dict):
            return [path]
        found = [d for key in sorted(wanted) for d in differences(actual.get(key), wanted[key], f"{path}.{key}")]
        for key in sorted(set(actual) - set(wanted)):
            where = re.sub(r"\[[0-9]+\]", "[]", f"{path}.{key}")
            empty_items = key == "Items" and actual[key] == [] and wanted.get("Quantity") == 0
            if not empty_items and actual[key] not in HARMLESS.get(where, ()):
                found.append(f"{path}.{key} (not in the intent)")
        return found
    if isinstance(wanted, list):
        if not isinstance(actual, list) or len(actual) != len(wanted):
            return [path]
        if path in UNORDERED and all(isinstance(x, str) for x in actual + wanted):
            return [] if sorted(actual) == sorted(wanted) else [path]       # the same members, each as often; their order is CloudFront's
        return [d for n, item in enumerate(wanted) for d in differences(actual[n], item, f"{path}[{n}]")]
    return [] if actual == wanted and type(actual) is type(wanted) else [path]


def drift(config, wanted, enabled=None):
    """The differences from the frozen intent, with Enabled as the phase wants it (None: either, during a removal)."""
    intent = dict(wanted)
    if enabled is None:         # either, as long as it is one of the two
        intent["Enabled"] = config.get("Enabled") if isinstance(config.get("Enabled"), bool) else True
    else:
        intent["Enabled"] = enabled
    return differences(config, intent)


def is_ours(config, wanted):
    """Whether it is this run's distribution at all: its caller reference and its one origin's name."""
    origins = (config.get("Origins") or {}).get("Items") or []
    return (config.get("CallerReference") == wanted["CallerReference"] and len(origins) == 1
            and origins[0].get("DomainName") == wanted["Origins"]["Items"][0]["DomainName"])


def as_intended(dist, config, wanted, enabled):
    """Refused when the actual configuration differs from what this run wrote down, apart from the phase's Enabled."""
    found = drift(config, wanted, enabled)
    if found:
        raise Refused(f"the distribution {dist} is not configured as this run wrote down (differs at: {', '.join(found[:8])}); "
                      "nothing further was changed: what this run already made stands, see --status")


def find_distribution(wanted):
    """(id, domain) of the one distribution with this run's comment, caller reference and origin, or None. A
    distribution with the run's comment and another reference or origin is not ours and stops the run."""
    answer = aws_.asked("the distributions", "cloudfront", "list-distributions").get("DistributionList")
    if not isinstance(answer, dict) or answer.get("IsTruncated") or answer.get("NextMarker"):
        raise Refused("the distributions did not read as one whole list")
    items = answer.get("Items") or []
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise Refused("the distributions did not read as a list")
    named = [i for i in items if i.get("Comment") == wanted["Comment"]]
    if not named:
        return None
    if len(named) != 1 or not DIST_ID.fullmatch(str(named[0].get("Id", ""))):
        raise Refused("more than one distribution carries this run's comment, or its id cannot be read; nothing was changed")
    config, _ = read_config(named[0]["Id"])
    if config is None or not is_ours(config, wanted):
        raise Refused(f"the distribution {named[0]['Id']} carries this run's comment and not its reference and origin; nothing was changed")
    return named[0]["Id"], named[0].get("DomainName")


def create_distribution(state, wall):
    """The create with the run's caller reference: safe to send again, and settled only by finding the distribution."""
    d = state["distribution"]
    if d.get("create"):
        d["create"].setdefault("sent_again_at", []).append(wall())
    else:
        d["create"] = mp.stamp(wall)
    mp.save(state)
    rc, _, err = aws_.aws("cloudfront", "create-distribution", "--distribution-config", json.dumps(d["config"]), "--output", "json")
    if rc != 0:
        say(f"the create's answer settles nothing ({aws_.code_of(err, 'CreateDistribution') or aws_.first_line(err)}); "
            "looking for the distribution by its reference")
    return find_distribution(d["config"])


def deployed(dist, wanted, enabled, pause, clock):
    """True once that distribution reads Deployed with the intended configuration and Enabled as wanted; False when it
    did not within the time. A configuration that differs from the intent is refused, not waited for."""
    end = clock() + DEPLOY_SECONDS
    while True:
        answer = aws_.asked("the distribution", "cloudfront", "get-distribution", "--id", dist).get("Distribution") or {}
        config = answer.get("DistributionConfig")
        if not isinstance(config, dict):
            raise Refused(f"the distribution {dist} did not read with its configuration")
        if config.get("Enabled") is enabled:
            as_intended(dist, config, wanted, enabled)
            if answer.get("Status") == "Deployed":
                return True
        if clock() >= end:
            return False
        pause(DEPLOY_PAUSE)


def ensure_distribution(state, wall, pause, clock):
    d = state.get("distribution")
    if d is None:
        d = state["distribution"] = {"config": distribution_config(state), "create": None, "disable": None, "delete": None}
        mp.save(state)                          # the whole intent, frozen before anything is sent
    if d["config"] != distribution_config(state):
        raise Refused("the distribution this run wrote down is another than the one it would make now; nothing was changed")
    if d["disable"] or d["delete"]:
        raise Refused("the distribution is being removed; finish with --remove")
    if not d.get("id"):
        found = find_distribution(d["config"])
        if not found:
            say("creating the distribution")
            found = create_distribution(state, wall)
        if not found:
            raise Refused("the distribution is not there after the create; whether a request still takes effect is not known. "
                          "Run the same command again: it uses the same reference, never a new one")
        d["id"], d["domain"] = found
        mp.save(state)
    config, _ = read_config(d["id"])
    if config is None:
        raise Refused(f"the distribution {d['id']} this run wrote down is not there; nothing was changed")
    as_intended(d["id"], config, d["config"], True)
    if not deployed(d["id"], d["config"], True, pause, clock):
        raise Refused(f"NOT CONFIRMED: the distribution {d['id']} does not read Deployed yet; run --pilot again in a few minutes: "
                      "it changes nothing and checks again")
    say(f"the distribution {d['id']} is Deployed at {d['domain']}")


def pilot(pause=time.sleep, clock=time.monotonic, wall=time.time, find=lookup, get=fetch):
    state = mp.load()
    if state is None or not any(a.get("seen") for a in ((state.get("sets") or {}).get("routing") or {}).get("creates", [])):
        raise Refused("the run's DNS is not there yet: make measure-parked ARGS=--dns first")
    if state.get("removed") or state.get("removing"):
        raise Refused(f"the run {state['run']} is removed or being removed; finish with --remove")
    owner = account()
    ensure_bucket(state, owner, wall)
    ensure_endpoint(state, find)
    record_answer(state, get)
    ensure_distribution(state, wall, pause, clock)
    say(f"DONE: the pilot's bucket and distribution are there. Nothing reaches the origin yet: {state['routing']['name']} has no address")


# --- the address of the trials -------------------------------------------------------------------------------------------------
def routing_set(state):
    r = state["routing"]
    return mp.rrset(r["name"], "TXT", [r["value"]])


def address_set(state):
    return mp.rrset(state["routing"]["name"], "A", [state["endpoint"]["address"]])


def address_entry(state):
    """The address record's entry in the state: created and deleted many times, so every create and every delete is
    kept for good, each with its marker and its trial."""
    entry = state["sets"].get("address")
    if entry is None:
        entry = state["sets"]["address"] = {"zone": state["zone"]["id"], "set": address_set(state), "creates": [], "delete": None, "deletes": []}
        mp.save(state)
    if (entry["zone"], entry["set"]) != (state["zone"]["id"], address_set(state)):
        raise Refused("the address this run wrote down is another than the one it would use now; nothing was changed")
    return entry


def address_state(state):
    """'absent' when the measurement name holds exactly its routing record, 'present' when exactly that and the
    recorded address. Anything else at the name (another address, an AAAA, an alias, a weighted set, a changed routing
    record) is a refusal: complete record sets are compared, and the order of a listing means nothing."""
    sets = mp.origin.at_name(state["zone"]["id"], state["routing"]["name"])
    for action, said in (("DELETE", "absent"), ("CREATE", "present")):
        if mp.name_holds(sets, action, address_set(state), [routing_set(state)]):
            return said
    raise Refused(f"the measurement name does not hold exactly its routing record, with or without the recorded address:\n"
                  f"{mp.origin.described(sets) or '  nothing'}\nnothing was changed")


def prepare_address(state, action, trial, wall):
    """The journal entry of one CREATE or DELETE of the address, saved before anything is sent, and returned. Refused
    while an earlier change of the address is unresolved or any change of this run is still pending, and when the name
    is not in the state the change starts from."""
    entry = address_entry(state)
    waiting = mp.open_op(entry)
    if waiting:
        how = "read as applied, and its propagation is not confirmed" if waiting.get("seen") else "does not read as applied"
        raise Refused(f"UNRESOLVED: a change of the address ({waiting['marker']}) was {mp.sent_ago(waiting, wall)} and {how}; "
                      "no other change of it is sent. See OPERATIONS (make measure-parked, UNRESOLVED)")
    if state.get("pending"):
        raise Refused(f"a change of this run is still pending ({', '.join(sorted(state['pending']))}); no change of the address is sent")
    start = {"CREATE": "absent", "DELETE": "present"}[action]
    if address_state(state) != start:
        raise Refused(f"the address is not {start}, so a {action} of it is not sent")
    # The receipt for a DELETE is this run's LATEST change of the address, by the order in which they were sent, being a
    # create that applied. Every earlier create stays in the state as evidence and gives no
    # right to delete: an address that is there after this run's own delete, or after a create that never applied, is
    # not this run's. A change attested as never having taken effect is no change. The limit: while
    # the latest effective change is this run's applied create, an address of exactly the recorded value that somebody
    # else removed and remade cannot be told from this run's own by these reads, and is deleted. Accepted for the run's
    # own disposable zone; it is no proof of exclusive ownership.
    done = sorted((a for a in entry["creates"] + entry["deletes"] if not a.get("attested") and not a.get("never_sent")), key=lambda a: a["seq"])
    latest = done[-1] if done else None
    if action == "DELETE" and not (latest is not None and latest in entry["creates"] and (latest.get("seen") or latest.get("synced"))):
        raise Refused("the address is at the name and this run's latest change of it is not a create that applied; it is not deleted")
    op = {**mp.stamp(wall, state, f"{action.lower()} address"), "seen": False, "trial": trial, "propagation": True, "confirmed": False,
          "seq": len(entry["creates"]) + len(entry["deletes"]) + 1}          # nothing is ever taken out, so this only grows
    if action == "DELETE":
        op["of"] = latest["marker"]                                          # the one create this delete removes
    entry["creates" if action == "CREATE" else "deletes"].append(op)     # sent, outcome unknown: on disk before the request
    mp.save(state)
    return op


def send_address(state, action, trial, wall):
    """One CREATE or DELETE of the address, journalled, sent and not waited for; settle_address() reads what holds.
    (A trial journals with prepare_address() and sends the request itself, to observe while the answer is outstanding.)"""
    op = prepare_address(state, action, trial, wall)
    entry = address_entry(state)
    mp.change_exact(state, op, entry["zone"], action, entry["set"], beside=[routing_set(state)], settle=False)
    return op


def authorities_hold(state, action, ask):
    """Whether every name server of the run's zone itself gives the state the change wants: the routing record, and
    the recorded address after a CREATE or no address after a DELETE. A server that gave no authoritative answer, or
    another answer, makes it no."""
    name, address, routing = state["routing"]["name"], state["endpoint"]["address"], state["routing"]["value"]
    wanted = [address] if action == "CREATE" else []
    return all(ask(server, name, "A") == wanted and ask(server, name, "TXT") == [routing] for server in state["zone"]["servers"])


def settle_address(state, op, action, pause, clock, ask=None):
    """After the observation. Three things, kept apart: `seen`, the change read
    as applied in Route 53's listing at some reading; whether the name holds NOW; and `confirmed`, the propagation:
    Route 53's INSYNC for this change's own id, or, when the id was lost, every name server of the run's zone giving
    the wanted state. True only when the name holds now, the change is confirmed and nothing of the run is pending.
    Until then the change stays the address's open change: nothing else is sent for it and no later stage goes on."""
    ask = ask or mp.origin.dig
    entry = address_entry(state)
    mp.settle_pending(state, pause, clock)
    holds = mp.settle_change(state, op, entry["zone"], action, entry["set"], [routing_set(state)])
    if holds and not op.get("confirmed"):
        if op.get("synced"):
            op["confirmed"], op["confirmed_by"] = True, "INSYNC"
        elif not op.get("change") and authorities_hold(state, action, ask):
            op["confirmed"], op["confirmed_by"] = True, "every name server of the run's zone"
        mp.save(state)
    return holds and bool(op.get("confirmed")) and not state.get("pending")


def remove_address(state, left, pause, clock, wall, ask=None):
    """The address's own stage of the removal, after the distribution and before the bucket: True when the name holds
    no address, confirmed, and no change of it is open. It is read afresh on every command that may still release the
    bucket: having passed once is an earlier reading, and no answer about the name now."""
    if not (state.get("zone") or {}).get("id") or not state.get("routing"):
        return True
    entry = (state.get("sets") or {}).get("address")
    if not entry:
        # No address was ever sent by this run. That is no proof that none is there: with the pilot's bucket in
        # play the name is read, and a record beside the routing record keeps the bucket and is said.
        if state.get("bucket"):
            sets = mp.origin.at_name(state["zone"]["id"], state["routing"]["name"])
            if sets and sets != [routing_set(state)]:
                left.append(f"the measurement name holds more than its routing record and this run sent no change of an address, so "
                            f"it was left and the bucket is kept:\n{mp.origin.described(sets)}")
                return False
        return True
    waiting = mp.open_op(entry)
    if waiting:
        action = "CREATE" if waiting in entry["creates"] else "DELETE"
        if settle_address(state, waiting, action, pause, clock, ask):
            waiting = None                      # it holds, and is confirmed: the one open change is settled
    if waiting:
        how = "read as applied, and its propagation is not confirmed" if waiting.get("seen") else "does not read as applied"
        left.append(f"UNRESOLVED: a change of the address ({waiting['marker']}) was {mp.sent_ago(waiting, wall)} and {how}; "
                    "the bucket and the run's DNS are kept. See OPERATIONS (make measure-parked, UNRESOLVED)")
        return False
    if mp.settle_pending(state, pause, clock):
        left.append("PENDING: a change of this run has not read INSYNC; the address's stage waits for it")
        return False
    if address_state(state) == "present":
        say(f"removing the address from {state['routing']['name']}")
        op = send_address(state, "DELETE", "removal", wall)
        if not settle_address(state, op, "DELETE", pause, clock, ask):
            left.append("NOT CONFIRMED: the address's delete is not confirmed (it must read as applied and be INSYNC, or, without its "
                        "change id, be given as gone by every name server of the run's zone); again: make measure-parked ARGS=--remove")
            return False
    return True


# --- status and removal -------------------------------------------------------------------------------------------------------
def status_lines(state):
    lines = []
    b, d = state.get("bucket"), state.get("distribution")
    if b:
        try:
            lines.append(f"the bucket {b['name']}: {bucket_state(b['name'], b['owner'])} ({len(b['creates'])} create(s) sent)")
        except Refused as exc:
            lines.append(f"the bucket {b['name']}: {exc}")
        if b.get("answer"):
            lines.append(f"the origin's recorded answer: {b['answer']['status']} {b['answer']['code']} at {state['endpoint']['address']}")
    if d:
        found = d.get("id") or "no id yet"
        if d.get("id"):
            config, _ = read_config(d["id"])
            found = f"{d['id']} at {d.get('domain')}: " + ("not there" if config is None else f"there, Enabled {config.get('Enabled')}")
        lines.append(f"the distribution: {found}")
    entry = (state.get("sets") or {}).get("address")
    if entry:
        try:
            now = address_state(state)
        except Refused as exc:
            now = str(exc).splitlines()[0]
        sent = [len([a for a in entry[k] if not a.get("never_sent")]) for k in ("creates", "deletes")]
        unsent = len(entry["creates"]) + len(entry["deletes"]) - sum(sent)
        lines.append(f"the address {entry['set']['ResourceRecords'][0]['Value']}: {now} ({sent[0]} create(s) and {sent[1]} delete(s) sent"
                     + (f"; {unsent} journalled and never sent" if unsent else "") + ")")
    return lines


def remove_pilot(state, left, pause, clock, wall, ask=None):
    """The pilot's removal, before the run's DNS goes: the distribution, then the bucket. Appends to `left` whatever is
    unresolved, pending or still there, and returns True only when both are confirmed gone (or were never sent). That
    is then written down (`pilot_removed`), and only from then on is the name not read again: the run's zone goes next."""
    if state.get("pilot_removed"):
        return True
    before = len(left)
    d, b = state.get("distribution"), state.get("bucket")
    if d and (d.get("id") or d.get("create")):
        if not d.get("id"):
            # A create was sent and no id is known. The same reference again makes the outcome definite (as for the zone).
            found = find_distribution(d["config"]) or create_distribution(state, wall)
            if not found:
                left.append("UNRESOLVED: the distribution's create was sent and no distribution is there, also after sending the "
                            "same reference again; run --remove again")
                return False
            d["id"], d["domain"] = found
            mp.save(state)
        config, etag = read_config(d["id"])
        if config is not None and not is_ours(config, d["config"]):
            raise Refused(f"the distribution {d['id']} does not read as this run's; nothing more was changed")
        if config is not None:
            as_intended(d["id"], config, d["config"], None)     # only Enabled may differ, and only this removal changes it
        if config is not None and config.get("Enabled") is not False:
            say(f"disabling the distribution {d['id']}")
            d["disable"] = d["disable"] or mp.stamp(wall)
            mp.save(state)
            rc, _, err = aws_.aws("cloudfront", "update-distribution", "--id", d["id"], "--if-match", etag,
                                  "--distribution-config", json.dumps({**config, "Enabled": False}), "--output", "json")
            if rc != 0:
                say(f"the update's answer settles nothing ({aws_.code_of(err, 'UpdateDistribution') or aws_.first_line(err)}); it is read")
            config, etag = read_config(d["id"])
        if config is not None:
            if config.get("Enabled") is not False or not deployed(d["id"], d["config"], False, pause, clock):
                left.append(f"NOT CONFIRMED: the distribution {d['id']} does not read disabled and Deployed yet; run --remove again "
                            "in a few minutes")
                return False
            say(f"deleting the distribution {d['id']}")
            d["delete"] = d["delete"] or mp.stamp(wall)
            mp.save(state)
            config, etag = read_config(d["id"])     # the configuration and ETag of now: what is deleted is what was read
            if config is not None:
                as_intended(d["id"], config, d["config"], False)
                aws_.aws("cloudfront", "delete-distribution", "--id", d["id"], "--if-match", etag, "--output", "json")
            config, _ = read_config(d["id"])
        if config is not None:
            left.append(f"the distribution {d['id']} is still there; again: make measure-parked ARGS=--remove")
            return False
        say(f"the distribution {d['id']} answers NoSuchDistribution")
    if not remove_address(state, left, pause, clock, wall, ask):
        return False
    if b:
        seen = bucket_state(b["name"], b["owner"])
        if seen == "ours" and not b["creates"]:
            left.append(f"a bucket named {b['name']} is this account's and this run sent no create for it, so it was left")
        elif seen == "absent" and mp.open_create(b) and not b["delete"]:
            left.append(f"UNRESOLVED: a create of the bucket {b['name']} was {mp.sent_ago(mp.open_create(b), wall)} and the bucket is "
                        "not there; whether it still takes effect is not known. See OPERATIONS (make measure-parked, UNRESOLVED)")
        elif b["creates"]:
            # Gone needs two things on every path into here, not only on the call that first sent the delete: S3's own
            # acknowledgement of a delete (it deleted it, or DeleteBucket's NoSuchBucket) and its own 404 for the bucket.
            if seen == "ours" and mp.open_create(b):
                mp.open_create(b)["seen"] = True
            if not (b["delete"] or {}).get("acknowledged"):
                say(f"deleting the bucket {b['name']}")
                b["delete"] = b["delete"] or mp.stamp(wall)
                mp.save(state)
                rc, _, err = aws_.aws("s3api", "delete-bucket", "--bucket", b["name"], "--expected-bucket-owner", b["owner"], "--output", "json")
                if rc == 0 or aws_.code_of(err, "DeleteBucket") == "NoSuchBucket":
                    b["delete"]["acknowledged"] = True
                    mp.save(state)
                else:
                    left.append(f"the bucket {b['name']}'s delete is not acknowledged ({aws_.code_of(err, 'DeleteBucket') or aws_.first_line(err)}); "
                                "again: make measure-parked ARGS=--remove")
            if b["delete"].get("acknowledged") and bucket_state(b["name"], b["owner"]) != "absent":
                left.append(f"the bucket {b['name']}'s delete was acknowledged and the bucket still reads as there; again: "
                            "make measure-parked ARGS=--remove")
    if len(left) != before:
        return False
    state["pilot_removed"] = True           # the distribution and the bucket are confirmed gone; nothing here needs the name
    mp.save(state)
    return True
