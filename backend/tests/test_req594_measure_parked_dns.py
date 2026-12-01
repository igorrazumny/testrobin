"""REQ-594 clause 6 (the parked measurement plan, revision 3, section 2 items 1 and 2):
make measure-parked ARGS=--dns, --status and --remove, the measurement's own zone, its delegation and its name.

deploy/aws/measure_parked.py is loaded as it is. The aws command is an account with hosted zones that answers as
Route 53 does (shapes read live, read-only, on 2026-11-30: list-hosted-zones-by-name gives an empty list for a name
that is not there; get-hosted-zone answers NoSuchHostedZone; a zone with records beyond its apex cannot be deleted).
The name servers and the public resolver are functions given to the script.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PARENT_ID, PARENT = "Z0PARENT", "testrobin.ai."
CHILD_SERVERS = ["ns-1.awsdns-01.org", "ns-2.awsdns-02.co.uk", "ns-3.awsdns-03.com", "ns-4.awsdns-04.net"]


def load():
    spec = importlib.util.spec_from_file_location("measure_parked", ROOT / "deploy" / "aws" / "measure_parked.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mp = load()


def said(code, operation, text="refused"):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: {text}\n"


def rr(name, kind, values, ttl=60):
    return {"Name": name, "Type": kind, "TTL": ttl, "ResourceRecords": [{"Value": v} for v in values]}


class Account:
    def __init__(self):
        self.calls, self.fail, self.next_id = [], {}, 1
        self.zones = {PARENT_ID: {"name": PARENT, "reference": "testrobin-1782659066", "private": False, "sets": [
            rr(PARENT, "NS", ["ns-170.awsdns-21.com."], 172800), rr(PARENT, "SOA", ["ns-170.awsdns-21.com. host. 1 7200 900 1209600 86400"], 900),
            {"Name": "app.testrobin.ai.", "Type": "A", "AliasTarget": {"DNSName": "d1.cloudfront.net."}},
            rr("www.testrobin.ai.", "CNAME", ["d2.cloudfront.net"], 500)]}}
        self.create = "ok"          # ok | lost-made | lost | denied
        self.change = "ok"          # ok | lost-made | lost | denied, or a function of (zone id, action) giving one of them
        self.insync, self.changes_made = True, 0      # whether GetChange says INSYNC; ids are one per change
        self.comments, self.hide_zone = {}, 0         # each change's comment by its id; listings that do not show a new zone yet
        self.delete_zone = "ok"     # ok | denied
        self.before = lambda cmd, args: None      # what a test looks at just before a call is answered

    def by(self, cmd):
        return [c for c in self.calls if " ".join(c[:2]) == cmd]

    def changes(self, zone=None):
        return [c for c in self.by("route53 change-resource-record-sets") if zone is None or c[c.index("--hosted-zone-id") + 1] == zone]

    def child(self):
        ids = [i for i in self.zones if i != PARENT_ID]
        return ids[0] if len(ids) == 1 else None

    def held(self, zid):
        z = self.zones[zid]
        return {"Id": f"/hostedzone/{zid}", "Name": z["name"], "CallerReference": z["reference"],
                "Config": {"Comment": "x", "PrivateZone": z["private"]}, "ResourceRecordSetCount": len(z["sets"])}

    def make_zone(self, name, reference, private=False):
        zid = f"Z0CHILD{self.next_id}"
        self.next_id += 1
        self.zones[zid] = {"name": name, "reference": reference, "private": private, "sets": [
            rr(name, "NS", [f"{s}." for s in CHILD_SERVERS], 172800), rr(name, "SOA", [f"{CHILD_SERVERS[0]}. host. 1 7200 900 1209600 86400"], 900)]}
        return zid

    def apply(self, zid, batch):
        (one,) = batch["Changes"]
        wanted, sets = one["ResourceRecordSet"], self.zones[zid]["sets"]
        same = [s for s in sets if (s["Name"], s["Type"]) == (wanted["Name"], wanted["Type"])]
        if one["Action"] == "CREATE":
            if same:
                return said("InvalidChangeBatch", "ChangeResourceRecordSets", "it already exists")
            sets.append(wanted)
        elif one["Action"] == "DELETE":
            if same != [wanted]:
                return said("InvalidChangeBatch", "ChangeResourceRecordSets", "the values provided do not match the current values")
            sets.remove(wanted)
        else:
            raise AssertionError(f"an action the script must never send: {one['Action']}")
        self.changes_made += 1
        self.comments[f"/change/C{self.changes_made:012d}"] = batch.get("Comment")
        return 0, json.dumps({"ChangeInfo": {"Id": f"/change/C{self.changes_made:012d}", "Status": "PENDING", "Comment": batch.get("Comment")}}), ""

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        self.before(cmd, args)
        if cmd in self.fail:
            return self.fail[cmd]
        if cmd == "route53 list-hosted-zones":
            return 0, json.dumps({"HostedZones": [self.held(i) for i in self.zones]}), ""
        if cmd == "route53 list-hosted-zones-by-name":
            named = [self.held(i) for i, z in self.zones.items() if z["name"] == after("--dns-name")]
            if self.hide_zone > 0:
                self.hide_zone, named = self.hide_zone - 1, []
            return 0, json.dumps({"HostedZones": named, "DNSName": after("--dns-name"), "IsTruncated": False, "MaxItems": "100"}), ""
        if cmd == "route53 create-hosted-zone":
            assert after("--hosted-zone-config") == "Comment=REQ-594 make measure-parked: disposable,PrivateZone=false"
            if self.create == "denied":
                return said("AccessDenied", "CreateHostedZone")
            if self.create == "lost":
                return 1, "", "TimeoutExpired"
            if any(z["reference"] == after("--caller-reference") for z in self.zones.values()):
                return said("HostedZoneAlreadyExists", "CreateHostedZone")
            zid = self.make_zone(after("--name"), after("--caller-reference"))
            if self.create == "lost-made":
                return 1, "", "TimeoutExpired"
            return 0, json.dumps({"HostedZone": self.held(zid), "DelegationSet": {"NameServers": CHILD_SERVERS},
                                  "ChangeInfo": {"Id": "/change/C0ZONECREATE", "Status": "PENDING"}}), ""
        if cmd == "route53 get-hosted-zone":
            if after("--id") not in self.zones:
                return said("NoSuchHostedZone", "GetHostedZone")
            servers = CHILD_SERVERS if after("--id") != PARENT_ID else ["ns-170.awsdns-21.com", "ns-612.awsdns-12.net"]
            return 0, json.dumps({"HostedZone": self.held(after("--id")), "DelegationSet": {"NameServers": servers}}), ""
        if cmd == "route53 list-resource-record-sets":
            sets = self.zones[after("--hosted-zone-id")]["sets"]
            if "--start-record-name" in args:
                here = sorted((s for s in sets if s["Name"] == after("--start-record-name")), key=lambda s: s["Type"])
                rest = here + [rr("zz-next.testrobin.ai.", "CNAME", ["x"], 500)]
                n = int(after("--max-items"))
                return 0, json.dumps({"ResourceRecordSets": rest[:n], "IsTruncated": len(rest) > n, "MaxItems": str(n)}), ""
            if "--no-paginate" not in args:      # as the AWS CLI really answers its own pagination (read live, 2026-12-01):
                return 0, json.dumps({"ResourceRecordSets": sets}), ""       # a complete listing carries no IsTruncated
            return 0, json.dumps({"ResourceRecordSets": sets[:100], "IsTruncated": len(sets) > 100, "MaxItems": "100"}), ""
        if cmd == "route53 change-resource-record-sets":
            batch = json.loads(after("--change-batch"))
            mode = self.change(after("--hosted-zone-id"), batch["Changes"][0]["Action"]) if callable(self.change) else self.change
            if mode == "denied":
                return said("AccessDenied", "ChangeResourceRecordSets")
            if mode == "lost":
                self.delayed = (after("--hosted-zone-id"), batch)     # the request that may still take effect
                return 1, "", "TimeoutExpired"
            answer = self.apply(after("--hosted-zone-id"), batch)
            return (1, "", "TimeoutExpired") if mode == "lost-made" else answer
        if cmd == "route53 get-change":
            info = {"Id": after("--id"), "Status": "INSYNC" if self.insync else "PENDING", "SubmittedAt": "2026-11-30T15:00:00Z"}
            if self.comments.get(after("--id")) is not None:
                info["Comment"] = self.comments[after("--id")]
            if after("--id") == "/change/C0NOSUCH":
                return said("NoSuchChange", "GetChange")
            return 0, json.dumps({"ChangeInfo": info}), ""
        if cmd == "route53 delete-hosted-zone":
            zid = after("--id")
            if self.delete_zone == "denied":
                return said("AccessDenied", "DeleteHostedZone")
            if any(not (s["Name"] == self.zones[zid]["name"] and s["Type"] in ("NS", "SOA")) for s in self.zones[zid]["sets"]):
                return said("HostedZoneNotEmpty", "DeleteHostedZone")
            del self.zones[zid]
            return 0, json.dumps({"ChangeInfo": {"Id": "/change/C0DELETE", "Status": "PENDING"}}), ""
        raise AssertionError(f"a call the stand-in does not know: {cmd}")

    # what DNS itself says, from the same zones
    def ask(self, server, name, kind):
        zid = self.child()
        if server in ("ns-170.awsdns-21.com", "ns-612.awsdns-12.net"):          # the production zone's own servers
            delegated = any(s["Type"] == "NS" and s["Name"] == name for s in self.zones[PARENT_ID]["sets"])
            return None if delegated else []                                   # a referral is no answer of their own
        if zid is None or server not in CHILD_SERVERS:
            return None
        return [r["Value"] for s in self.zones[zid]["sets"] if (s["Name"], s["Type"]) == (name, kind) for r in s["ResourceRecords"]]

    def look(self, name, kind):
        zid = self.child()
        delegated = zid and any(s["Type"] == "NS" and s["Name"] == self.zones[zid]["name"] for s in self.zones[PARENT_ID]["sets"])
        return self.ask(CHILD_SERVERS[0], name, kind) if delegated else []


class Clock:
    def __init__(self):
        self.now = 0.0

    def pause(self, seconds):
        self.now += seconds

    def __call__(self):
        return self.now


@pytest.fixture
def world(monkeypatch, tmp_path):
    account, clock = Account(), Clock()
    monkeypatch.setattr(mp.aws_, "aws", account.aws)
    monkeypatch.setattr(mp, "aws_once", account.aws)
    monkeypatch.setenv("MEASURE_PARKED_STATE", str(tmp_path / "state" / "run.json"))
    account.state = lambda: json.loads((tmp_path / "state" / "run.json").read_text())
    account.path = tmp_path / "state" / "run.json"
    account.wall = 1_800_000_000.0
    account.dns = lambda: mp.dns(clock.pause, clock, lambda *a: account.ask(*a), lambda *a: account.look(*a), lambda: account.wall)
    account.remove = lambda: mp.remove(clock.pause, clock, lambda *a: account.ask(*a), lambda: account.wall)
    return account


def test_a_new_run_makes_its_zone_its_delegation_and_its_name_each_after_its_receipt(world, capsys):
    seen = {}

    def before(cmd, args):
        if cmd == "route53 create-hosted-zone":
            seen["zone"] = world.state()["zone"]                     # the reference is on disk before the create
        if cmd == "route53 change-resource-record-sets":
            seen.setdefault("changes", []).append(json.loads(json.dumps(world.state())))
    world.before = before
    parent_before = json.dumps([s for s in world.zones[PARENT_ID]["sets"]])
    world.dns()
    state, child = world.state(), world.child()
    run = state["run"]
    assert mp.RUN.fullmatch(run) and state["zone"] == {"name": f"m{run}.testrobin.ai.", "reference": f"testrobin-measure-parked-{run}",
                                                       "id": child, "servers": sorted(CHILD_SERVERS),
                                                       "create": {"sent_at": world.wall, "change": "/change/C0ZONECREATE", "synced": True}}
    assert seen["zone"] == {"name": f"m{run}.testrobin.ai.", "reference": f"testrobin-measure-parked-{run}",
                            "create": {"sent_at": world.wall, "change": None, "synced": False}}, "sent, on disk, before the create"
    (create,) = world.by("route53 create-hosted-zone")
    assert create[create.index("--caller-reference") + 1] == f"testrobin-measure-parked-{run}"
    # the one change to the production zone: a CREATE of the NS record set at the run's own name
    (to_parent,) = world.changes(PARENT_ID)
    delegation = rr(f"m{run}.testrobin.ai.", "NS", [f"{s}." for s in sorted(CHILD_SERVERS)])
    assert json.loads(to_parent[to_parent.index("--change-batch") + 1])["Changes"] == [{"Action": "CREATE", "ResourceRecordSet": delegation}]
    marker = state["sets"]["delegation"]["creates"][0]["marker"]
    assert mp.re.fullmatch(f"REQ-594 measure-parked {run} create delegation [0-9a-f]{{16}}", marker)
    assert json.loads(to_parent[to_parent.index("--change-batch") + 1])["Comment"] == marker, "the request carries its attempt's marker"
    sent = {"sent_at": world.wall, "change": None, "synced": False, "seen": False}
    assert seen["changes"][0]["sets"]["delegation"] == {"zone": PARENT_ID, "set": delegation, "creates": [{**sent, "marker": marker}], "delete": None}
    assert state["sets"]["delegation"]["creates"] == [{"sent_at": world.wall, "change": "/change/C000000000001", "synced": True, "seen": True,
                                                       "marker": marker}]
    assert state["v"] == 2
    assert state["pending"] == {}
    assert world.zones[PARENT_ID]["sets"][:4] == json.loads(parent_before) and world.zones[PARENT_ID]["sets"][4:] == [delegation]
    # the measurement name: a routing record in the origin name's form, and no address
    (to_child,) = world.changes(child)
    routing = json.loads(to_child[to_child.index("--change-batch") + 1])["Changes"][0]["ResourceRecordSet"]
    assert routing == rr(f"origin.m{run}.testrobin.ai.", "TXT", [state["routing"]["value"]]) and mp.origin.BOOT.fullmatch(state["routing"]["value"])
    assert seen["changes"][1]["routing"] == state["routing"], "the value was on disk before it was sent"
    assert seen["changes"][1]["sets"]["routing"]["creates"] == [{**sent, "marker": state["sets"]["routing"]["creates"][0]["marker"]}]
    assert state["sets"]["routing"]["creates"][0]["marker"] != marker
    out = capsys.readouterr().out
    assert f"DONE: the measurement name origin.m{run}.testrobin.ai. exists in the run's own zone" in out
    assert "through the delegation (1.1.1.1)" in out


def test_the_same_command_again_changes_nothing(world, capsys):
    world.dns()
    calls = len(world.calls)
    world.dns()
    after = world.calls[calls:]
    assert not any(c[1] in ("create-hosted-zone", "change-resource-record-sets", "delete-hosted-zone") for c in after)
    assert "already there, alone at its name" in capsys.readouterr().out and len(world.zones) == 2


def test_a_lost_answer_to_the_zones_create_is_settled_by_its_reference_never_by_a_new_one(world):
    world.create = "lost-made"
    world.dns()
    assert len(world.by("route53 create-hosted-zone")) == 1 and world.state()["zone"]["id"] == world.child()
    again = Account()
    world.zones, world.calls, world.create = again.zones, [], "lost"
    world.path.unlink()
    with pytest.raises(mp.Refused, match="is not there after the create; whether a request still takes effect is not known"):
        world.dns()
    first = world.state()
    assert "id" not in first["zone"] and len(world.zones) == 1
    world.create = "ok"
    world.dns()
    references = {c[c.index("--caller-reference") + 1] for c in world.by("route53 create-hosted-zone")}
    assert references == {first["zone"]["reference"]} and world.state()["run"] == first["run"]


def test_a_create_that_an_earlier_try_already_made_is_found_not_made_twice(world):
    world.create = "lost"
    with pytest.raises(mp.Refused):
        world.dns()
    state = world.state()
    world.make_zone(state["zone"]["name"], state["zone"]["reference"])      # the lost request took effect after all
    world.create = "ok"
    world.dns()
    assert len(world.by("route53 create-hosted-zone")) == 1 and len(world.zones) == 2


@pytest.mark.parametrize("reference,private", [("somebody-else", False), (None, True)])
def test_a_zone_of_that_name_this_run_did_not_make_stops_the_run(world, reference, private):
    world.create = "lost"
    with pytest.raises(mp.Refused):
        world.dns()
    z = world.state()["zone"]
    world.make_zone(z["name"], reference or z["reference"], private)
    world.create = "ok"
    with pytest.raises(mp.Refused, match="that this run did not make"):
        world.dns()
    assert world.changes() == [] and len(world.by("route53 create-hosted-zone")) == 1


def test_something_else_at_the_delegations_name_is_refused_and_the_production_zone_is_not_changed(world):
    world.create = "lost"
    with pytest.raises(mp.Refused):
        world.dns()
    name = world.state()["zone"]["name"]
    world.zones[PARENT_ID]["sets"].append(rr(name, "A", ["203.0.113.7"]))
    before = json.dumps(world.zones[PARENT_ID]["sets"])
    world.create = "ok"
    with pytest.raises(mp.Refused, match=f"something else is at {name}, so nothing was changed"):
        world.dns()
    assert world.changes() == [] and json.dumps(world.zones[PARENT_ID]["sets"]) == before


def test_a_change_whose_answer_is_lost_is_settled_by_reading_and_a_denied_one_is_refused(world):
    world.change = "lost-made"
    world.dns()
    assert len(world.changes()) == 2
    denied = Account()
    world.zones, world.calls, world.change = denied.zones, [], "denied"
    world.path.unlink()
    with pytest.raises(mp.Refused, match="after the CREATE, m[0-9a-f]{12}.testrobin.ai. reads as:\n  nothing\nwhether the request still takes effect is not known"):
        world.dns()
    assert len(world.zones[PARENT_ID]["sets"]) == 4


def test_not_confirmed_until_the_servers_and_the_resolver_give_the_record(world, capsys):
    look = world.look
    world.look = lambda name, kind: []                               # an older "no such name" is still kept outside
    with pytest.raises(mp.Refused, match="NOT CONFIRMED: the records are in Route 53's listings"):
        world.dns()
    assert "DONE" not in capsys.readouterr().out
    world.look, ask = look, world.ask
    world.ask = lambda server, name, kind: None if server == CHILD_SERVERS[2] else ask(server, name, kind)
    with pytest.raises(mp.Refused, match="NOT CONFIRMED"):
        world.dns()
    assert f"{CHILD_SERVERS[2]}: no authoritative answer" in capsys.readouterr().out
    world.ask = ask
    world.dns()
    assert len(world.changes()) == 2 and "DONE" in capsys.readouterr().out


def test_remove_takes_away_the_runs_records_its_delegation_and_its_zone_and_nothing_else(world, capsys):
    world.dns()
    child, state = world.child(), world.state()
    world.zones[child]["sets"].append(rr(state["routing"]["name"], "A", ["203.0.113.7"]))      # a trial's address
    others = json.dumps(world.zones[PARENT_ID]["sets"][:4])
    world.remove()
    assert list(world.zones) == [PARENT_ID] and json.dumps(world.zones[PARENT_ID]["sets"]) == others
    deleted = [json.loads(c[c.index("--change-batch") + 1])["Changes"][0] for c in world.changes()[2:]]
    assert [d["Action"] for d in deleted] == ["DELETE"] * 3
    assert [(d["ResourceRecordSet"]["Name"], d["ResourceRecordSet"]["Type"]) for d in deleted][-1] == (state["zone"]["name"], "NS")
    assert world.state()["removed"] and "REMOVED: the run's records, its delegation and its zone read as gone, and no change is pending" in capsys.readouterr().out
    calls = len(world.calls)
    world.remove()                                                   # again: nothing is left to do
    assert not any(c[1] in ("change-resource-record-sets", "delete-hosted-zone") for c in world.calls[calls:])
    with pytest.raises(mp.Refused, match="is removed or being removed"):
        world.dns()


def test_a_delegation_somebody_changed_is_left_and_said(world):
    world.dns()
    name = world.state()["zone"]["name"]
    ns = next(s for s in world.zones[PARENT_ID]["sets"] if s["Name"] == name)
    ns["ResourceRecords"] = [{"Value": "ns.elsewhere.example."}]
    with pytest.raises(mp.Refused, match="STILL THERE OR NOT CONFIRMED:\nwhat is at .* is not the delegation this run made, so it was left"):
        world.remove()
    assert ns in world.zones[PARENT_ID]["sets"] and "removed" not in world.state()
    assert world.child() is not None, "the run's zone is kept while the name still delegates somewhere"
    assert not any(json.loads(c[c.index("--change-batch") + 1])["Changes"][0]["Action"] == "DELETE" for c in world.changes(PARENT_ID))


def test_a_zone_that_could_not_be_deleted_is_reported_as_still_there(world):
    world.dns()
    world.delete_zone = "denied"
    with pytest.raises(mp.Refused, match="STILL THERE OR NOT CONFIRMED:\nthe run's zone Z0CHILD1 is still there \\(AccessDenied\\); again: make measure-parked ARGS=--remove"):
        world.remove()
    assert "removed" not in world.state()
    world.delete_zone = "ok"
    world.remove()
    assert world.state()["removed"] and list(world.zones) == [PARENT_ID]


# --- an operation's outcome stays what it is across commands ----------------------

def test_a_change_that_is_still_pending_is_kept_and_asked_again_by_the_next_command(world, capsys):
    world.insync = False
    with pytest.raises(mp.Refused, match="NOT CONFIRMED"):
        world.dns()
    pending = world.state()["pending"]
    assert sorted(pending) == ["/change/C000000000001", "/change/C000000000002", "/change/C0ZONECREATE"]
    assert "CREATE NS at" in pending["/change/C000000000001"] and "the create of the run's zone" in pending["/change/C0ZONECREATE"]
    assert world.state()["sets"]["delegation"]["creates"][0]["synced"] is False and world.state()["zone"]["create"]["synced"] is False
    mp.status(lambda *a: world.ask(*a), lambda *a: world.look(*a))
    assert "a change this run knows as not yet INSYNC: /change/C000000000001" in capsys.readouterr().out
    world.insync = True
    world.dns()
    state = world.state()
    assert state["pending"] == {} and len(world.changes()) == 2 and "DONE" in capsys.readouterr().out
    assert state["zone"]["create"]["synced"] is True and all(e["creates"][0]["synced"] for e in state["sets"].values()), \
        "an id that leaves the pending list marks its operation"


def test_removal_does_not_go_past_a_delete_that_is_still_pending(world, capsys):
    world.dns()
    world.insync = False
    with pytest.raises(mp.Refused, match="STILL THERE OR NOT CONFIRMED:\n(.|\n)*PENDING: Route 53 has not said INSYNC for /change/C000000000004 "
                                         "\\(DELETE NS at (.|\n)*Nothing is called removed"):
        world.remove()
    state = world.state()
    assert world.child() is not None and "removed" not in state and world.by("route53 delete-hosted-zone") == []
    with pytest.raises(mp.Refused, match="the run's zone Z0CHILD1 is kept: a change is still pending"):
        world.remove()
    assert len([c for c in world.changes() if '"DELETE"' in c[c.index("--change-batch") + 1]]) == 2, "no delete is sent twice"
    world.insync = True
    world.remove()
    assert world.child() is None and world.state()["removed"] and world.state()["pending"] == {}


def test_the_zones_own_delete_is_pending_until_route53_says_in_sync(world):
    world.dns()
    real = world.aws

    def aws(*args):
        if args[:2] == ("route53", "get-change") and "/change/C0DELETE" in args:
            return 0, json.dumps({"ChangeInfo": {"Id": "/change/C0DELETE", "Status": "PENDING"}}), ""
        return real(*args)
    mp.aws_.aws = aws
    with pytest.raises(mp.Refused, match="PENDING: Route 53 has not said INSYNC for /change/C0DELETE \\(the delete of the run's zone Z0CHILD1\\)"):
        world.remove()
    assert "removed" not in world.state() and world.state()["zone"]["delete"]["change"] == "/change/C0DELETE"
    mp.aws_.aws = real
    world.remove()
    assert world.state()["removed"] and len(world.by("route53 delete-hosted-zone")) == 1


def test_a_zone_create_with_an_unknown_outcome_is_settled_by_its_reference_also_in_removal(world):
    world.create = "lost"
    with pytest.raises(mp.Refused):
        world.dns()
    z = world.state()["zone"]
    with pytest.raises(mp.Refused, match="UNRESOLVED: the create of the run's zone was sent and the zone is not there, also after sending the "
                                         "same reference again"):
        world.remove()
    assert "removed" not in world.state()
    assert {c[c.index("--caller-reference") + 1] for c in world.by("route53 create-hosted-zone")} == {z["reference"]}
    world.wall += 30 * 24 * 3600                                     # no passing of time settles it
    with pytest.raises(mp.Refused, match="UNRESOLVED"):
        world.remove()
    world.create = "ok"                                              # the same reference again now has a definite answer
    world.remove()
    assert world.child() is None and world.state()["removed"] and len(world.zones) == 1
    late = Account()
    world.zones, world.calls, world.create = late.zones, [], "lost"
    world.path.unlink()
    with pytest.raises(mp.Refused):
        world.dns()
    z = world.state()["zone"]
    world.make_zone(z["name"], z["reference"])                       # the lost request had taken effect
    world.remove()
    assert world.child() is None and world.state()["removed"] and world.by("route53 create-hosted-zone")[1:] == []


def lose_the_delegations_create(world):
    world.change = lambda zone, action: "lost" if zone == PARENT_ID and action == "CREATE" else "ok"
    with pytest.raises(mp.Refused, match="whether the request still takes effect is not known"):
        world.dns()
    world.change = "ok"


def test_a_record_create_with_an_unknown_outcome_is_never_sent_again_by_itself(world):
    lose_the_delegations_create(world)
    attempt = world.state()["sets"]["delegation"]["creates"]
    assert len(attempt) == 1 and {k: v for k, v in attempt[0].items() if k != "marker"} == {"sent_at": world.wall, "change": None, "synced": False, "seen": False}
    world.wall += 30 * 24 * 3600
    for _ in range(2):
        with pytest.raises(mp.Refused, match="UNRESOLVED: a create of the delegation was sent 2592000 s ago and m[0-9a-f]{12}.testrobin.ai. reads "
                                             "empty. Whether that request still takes effect is not known, so it is not sent again"):
            world.dns()
    assert len(world.changes(PARENT_ID)) == 1 and world.state()["sets"]["delegation"]["creates"] == attempt


def test_the_runs_zone_is_kept_while_its_delegations_create_is_unresolved_however_long(world):
    lose_the_delegations_create(world)
    world.wall += 30 * 24 * 3600
    with pytest.raises(mp.Refused, match="UNRESOLVED: a create of the delegation was sent 2592000 s ago and m[0-9a-f]{12}.testrobin.ai. reads empty; "
                                         "whether it still takes effect is not known. The run's zone is kept(.|\n)*"
                                         "the run's zone Z0CHILD1 is kept: its delegation is not confirmed gone"):
        world.remove()
    assert world.child() is not None and world.by("route53 delete-hosted-zone") == [] and "removed" not in world.state()
    world.apply(*world.delayed)                                      # the request takes effect after all, a month later
    world.remove()
    assert world.child() is None and len(world.zones[PARENT_ID]["sets"]) == 4 and world.state()["removed"]
    assert len(world.changes(PARENT_ID)) == 2, "the lost create, then the delete of what it made"
    assert world.state()["sets"]["delegation"]["creates"][0]["seen"] is True


def test_a_late_first_create_cannot_hide_behind_a_second_one(world):
    """A second create's success overwrote the first attempt's unknown."""
    lose_the_delegations_create(world)
    with pytest.raises(mp.Refused, match="UNRESOLVED"):
        world.dns()                                                  # a second --dns sends nothing
    assert len(world.changes(PARENT_ID)) == 1
    world.apply(*world.delayed)                                      # the first and only request arrives
    world.dns()
    creates = world.state()["sets"]["delegation"]["creates"]
    assert len(creates) == 1 and creates[0]["seen"] is True and len(world.changes(PARENT_ID)) == 1
    world.remove()
    assert world.child() is None and len(world.zones[PARENT_ID]["sets"]) == 4 and world.state()["removed"]


def attest(world, key="delegation", reason="the request's connection was reset before it was sent; the client's debug log shows no bytes written",
           evidence="scratch/aws-debug-2026-11-30.log lines 40 to 52"):
    mp.resolve_create(key, reason=reason, evidence=evidence, wall=lambda: world.wall, who="igor")


def test_an_attestation_is_bound_to_the_one_attempt_and_kept_with_its_reason_and_evidence(world, capsys):
    with pytest.raises(mp.Refused, match="no run"):
        mp.resolve_create("delegation", reason="r", evidence="e")
    lose_the_delegations_create(world)
    with pytest.raises(mp.Refused, match="no create of the routing record is unresolved; nothing but the journal was changed"):
        attest(world, "routing")
    for reason, evidence in ((None, None), ("", "x"), ("a reason", " "), ("a reason", None)):
        with pytest.raises(mp.Refused, match="an attestation needs a reason and a reference to its evidence"):
            mp.resolve_create("delegation", reason=reason, evidence=evidence, who="igor")
    before = world.state()["sets"]["delegation"]["creates"][0]
    assert "attested" not in before and len(world.state()["journal"]) == 5, "every refused call is in the journal"
    world.wall += 600
    attest(world)
    state = world.state()
    first = state["sets"]["delegation"]["creates"][0]
    assert first["seen"] is False and first["synced"] is False, "an attestation is neither a reading nor INSYNC"
    assert first["attested"] == {"by": "igor", "at": first["attested"]["at"], "reason": "the request's connection was reset before it was sent; "
                                 "the client's debug log shows no bytes written", "evidence": "scratch/aws-debug-2026-11-30.log lines 40 to 52",
                                 "that": "this one request cannot take effect", "zone": PARENT_ID, "action": "CREATE",
                                 "set": state["sets"]["delegation"]["set"]}
    assert state["journal"][-1]["outcome"] == "attested by the operator" and state["journal"][-1]["attempt"] == first["marker"]
    assert "This is an attestation, not a reading" in capsys.readouterr().out
    world.dns()                                                      # only now is another create sent
    creates = world.state()["sets"]["delegation"]["creates"]
    assert len(creates) == 2 and creates[0] == first and creates[1]["seen"] is True and creates[1]["marker"] != first["marker"]
    assert len(world.changes(PARENT_ID)) == 2
    mp.status(lambda *a: world.ask(*a), lambda *a: world.look(*a))
    assert "has not been read as applied: attested unable to take effect by igor at" in capsys.readouterr().out
    again = Account()
    world.zones, world.calls = again.zones, []
    world.path.unlink()
    lose_the_delegations_create(world)
    attest(world)
    world.remove()                                                   # with the attestation the zone may go
    assert world.child() is None and world.state()["removed"]


def test_a_change_id_is_bound_only_by_this_attempts_marker(world):
    world.dns()                                                      # an unrelated run's changes exist and are INSYNC
    unrelated = "/change/C000000000002"
    other = Account()
    comments = dict(world.comments)
    world.zones, world.calls = other.zones, []
    world.path.unlink()
    lose_the_delegations_create(world)
    world.comments.update(comments)
    attempt = world.state()["sets"]["delegation"]["creates"][0]
    world.comments["/change/C0NOCOMMENT"] = None
    for given, why in (("C123", "a change id has the form"), ("/change/C0NOSUCH", "Route 53 did not give the change /change/C0NOSUCH \\(NoSuchChange\\)"),
                       (unrelated, "does not carry this attempt's marker, so it is not this request's"),
                       ("/change/C0NOCOMMENT", "does not carry this attempt's marker")):
        with pytest.raises(mp.Refused, match=why + ".*; nothing but the journal was changed"):
            mp.resolve_create("delegation", given, who="igor")
    state = world.state()
    assert state["sets"]["delegation"]["creates"][0] == attempt and set(state["pending"]) == {"/change/C0ZONECREATE"}, \
        "no id that is not this attempt's was written down as its change"
    assert [e["given"] for e in state["journal"]] == [{"change": g} for g in ("C123", "/change/C0NOSUCH", unrelated, "/change/C0NOCOMMENT")]
    world.comments["/change/C0RECOVERED"] = attempt["marker"]         # the id of the request that was in fact accepted
    world.insync = False
    mp.resolve_create("delegation", "/change/C0RECOVERED", who="igor")
    state = world.state()
    assert state["pending"]["/change/C0RECOVERED"].endswith("(id brought by the operator)")
    assert state["sets"]["delegation"]["creates"][0]["change"] == "/change/C0RECOVERED"
    assert state["journal"][-1]["outcome"] == "bound to the attempt by its marker; Route 53 says PENDING"
    with pytest.raises(mp.Refused, match="Route 53 is known to have accepted this attempt as /change/C0RECOVERED; GetChange decides it, not a word"):
        attest(world)                                                # a known accepted request is not attested away
    world.comments["/change/C0OTHER"] = attempt["marker"]
    with pytest.raises(mp.Refused, match="already known to Route 53 as /change/C0RECOVERED; another id is not put in its place"):
        mp.resolve_create("delegation", "/change/C0OTHER", who="igor")
    assert "attested" not in world.state()["sets"]["delegation"]["creates"][0]
    with pytest.raises(mp.Refused, match="PENDING: Route 53 has not said INSYNC for /change/C0RECOVERED"):
        world.remove()
    assert world.child() is not None, "an accepted change is pending until INSYNC, like any other"
    world.insync = True
    world.apply(*world.delayed)                                      # and what it made is read and removed in the normal way
    world.remove()
    assert world.child() is None and len(world.zones[PARENT_ID]["sets"]) == 4 and world.state()["removed"]


def test_a_record_that_reads_as_there_after_an_attestation_is_taken_as_read(world, capsys):
    lose_the_delegations_create(world)
    attest(world)
    world.apply(*world.delayed)                                      # the attestation was wrong
    world.dns()
    out = capsys.readouterr().out
    assert "NOTE: the delegation reads as there although its create was attested unable to take effect; the reading stands" in out
    creates = world.state()["sets"]["delegation"]["creates"]
    assert len(creates) == 1 and creates[0]["seen"] is True and len(world.changes(PARENT_ID)) == 1


def test_removal_recovers_the_zone_by_the_original_reference_and_keeps_its_known_change_id(world):
    world.hide_zone = 3                                              # accepted with an id, and not yet in the listings
    with pytest.raises(mp.Refused, match="is not there after the create"):
        world.dns()
    z = world.state()["zone"]
    assert z["create"]["change"] == "/change/C0ZONECREATE" and "id" not in z and world.child() is not None
    world.insync = False
    with pytest.raises(mp.Refused, match="PENDING: Route 53 has not said INSYNC for /change/C0ZONECREATE"):
        world.remove()
    creates = world.by("route53 create-hosted-zone")
    assert len(creates) == 2 and {c[c.index("--caller-reference") + 1] for c in creates} == {z["reference"]}
    assert world.state()["zone"]["create"]["change"] == "/change/C0ZONECREATE" and world.state()["zone"]["id"] == world.child()
    world.insync = True
    world.remove()
    assert world.child() is None and world.state()["removed"] and len(world.by("route53 create-hosted-zone")) == 2


def test_removal_does_not_delete_a_delegation_this_run_never_sent_a_create_for(world):
    """A planned exact value is no receipt of a sent creation."""
    real, state_at = world.aws, {}

    def aws(*args):                                                  # the exact record is there before this run reads the name
        if args[:2] == ("route53", "get-hosted-zone") and world.child() and not state_at:
            z = world.state()["zone"]
            world.zones[PARENT_ID]["sets"].append(rr(z["name"], "NS", [f"{s}." for s in sorted(CHILD_SERVERS)]))
            state_at["done"] = True
        return real(*args)
    mp.aws_.aws = aws
    with pytest.raises(mp.Refused, match="the delegation is at its name and this run's state holds no request for it"):
        world.dns()
    mp.aws_.aws = real
    assert world.state()["sets"]["delegation"]["creates"] == [] and world.changes(PARENT_ID) == []
    with pytest.raises(mp.Refused, match="a delegation is at m[0-9a-f]{12}.testrobin.ai. in testrobin.ai. and this run sent no create for it, so it "
                                         "was left(.|\n)*the run's zone Z0CHILD1 is kept: its delegation is not confirmed gone"):
        world.remove()
    assert world.changes(PARENT_ID) == [], "no DELETE in the production zone without a CREATE of this run's"
    assert len(world.zones[PARENT_ID]["sets"]) == 5 and world.child() is not None and "removed" not in world.state()


def test_a_repeated_zone_create_keeps_its_first_entry_and_every_id(world):
    """The second --dns replaced the zone create's entry with a fresh one."""
    world.hide_zone, world.insync = 3, False
    with pytest.raises(mp.Refused, match="is not there after the create"):
        world.dns()
    first = world.state()["zone"]["create"]
    assert first["change"] == "/change/C0ZONECREATE"
    world.wall += 60
    with pytest.raises(mp.Refused):
        world.dns()                                                  # the same reference again; the listing still hides it
    world.insync = True
    world.dns()
    create = world.state()["zone"]["create"]
    assert create["sent_at"] == first["sent_at"] and create["change"] == "/change/C0ZONECREATE" and create["synced"] is True
    assert create["sent_again_at"] == [first["sent_at"] + 60] and world.state()["pending"] == {}


def test_a_record_the_state_holds_no_request_for_is_not_adopted(world):
    world.dns()
    state = world.state()
    state["sets"]["delegation"]["creates"] = []                      # as a state that lost its entries would read
    world.path.write_text(json.dumps(state))
    calls = len(world.changes())
    with pytest.raises(mp.Refused, match="the delegation is at its name and this run's state holds no request for it"):
        world.dns()
    assert len(world.changes()) == calls


def test_every_change_id_ever_known_for_an_operation_stays(world):
    world.dns()
    state = world.state()
    op = state["zone"]["create"]
    assert mp.keep_change(state, op, json.dumps({"ChangeInfo": {"Id": "/change/C0SECOND"}}), "the same create, answered again") == "/change/C0SECOND"
    assert op["change"] == "/change/C0SECOND" and op["earlier"] == ["/change/C0ZONECREATE"]
    assert world.state()["pending"] == {"/change/C0SECOND": "the same create, answered again"}
    assert mp.keep_change(state, op, "no json", "x") is None and mp.keep_change(state, op, json.dumps({"ChangeInfo": {"Id": "C1"}}), "x") is None
    assert op["change"] == "/change/C0SECOND"


def test_a_state_of_an_older_form_is_not_concluded_from(world):
    world.path.parent.mkdir(parents=True)
    world.path.write_text(json.dumps({"v": 1, "run": "ab" * 6, "zone": {"name": "mabababababab.testrobin.ai.", "reference": "r"},
                                      "sets": {"delegation": {"zone": PARENT_ID, "set": {}, "create": {"seen": True}, "delete": None}}}))
    for run in (world.dns, world.remove, lambda: mp.status(world.ask, world.look), lambda: attest(world)):
        with pytest.raises(mp.Refused, match="is not a run's state of this script's version 2"):
            run()
    assert world.calls == []


def test_the_real_cli_sends_one_request_for_a_change_whatever_retry_setting_it_inherits(monkeypatch, tmp_path):
    """The real aws program against a server on this machine that answers every request with a retryable failure:
    one attempt in the state must be one request on the wire."""
    import http.server
    import shutil
    import threading
    if not shutil.which("aws"):
        pytest.skip("the aws program is not installed")
    hits = []

    class Failing(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits.append(self.path)
            body = b"<ErrorResponse><Error><Type>Receiver</Type><Code>ServiceUnavailable</Code><Message>try again</Message></Error></ErrorResponse>"
            self.send_response(503)
            self.send_header("Content-Type", "text/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Failing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):      # made-up values: the server checks nothing
        monkeypatch.setenv(name, "test")
    monkeypatch.setenv("AWS_ENDPOINT_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "3")                     # what the operator's shell or profile may hold
    batch = json.dumps({"Comment": "x", "Changes": [{"Action": "CREATE", "ResourceRecordSet": rr("a.example.", "TXT", ['"x"'])}]})
    try:
        rc, _, err = mp.aws_once("route53", "change-resource-record-sets", "--hosted-zone-id", "Z0TEST", "--change-batch", batch)
        once = len(hits)
        mp.aws_.aws("route53", "change-resource-record-sets", "--hosted-zone-id", "Z0TEST", "--change-batch", batch)
        inherited = len(hits) - once
    finally:
        server.shutdown()
    assert rc != 0 and once == 1, (once, err)
    assert inherited == 3, "the control: without the override the same program sends as many as it inherits"


def test_a_record_change_is_one_request_on_the_wire(monkeypatch):
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, "{}", ""

    def run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"])
        return Done
    monkeypatch.setattr(mp.subprocess, "run", run)
    assert mp.aws_once("route53", "change-resource-record-sets") == (0, "{}", "")
    assert seen["env"]["AWS_MAX_ATTEMPTS"] == "1" and seen["cmd"][:3] == ["aws", "route53", "change-resource-record-sets"]
    source = (ROOT / "deploy" / "aws" / "measure_parked.py").read_text()
    assert source.count('"change-resource-record-sets"') == 1 and source.count("aws_once(*batch_args(") == 1, "one place builds it, one sends it here"
    assert 'aws_.aws(*batch_args' not in source and 'aws_.aws("route53", "change-resource-record-sets"' not in source
    assert "EXPIRY" not in source, "no passing of time settles an unknown outcome"


def test_a_delegations_delete_with_a_lost_answer_counts_only_when_the_production_zones_servers_say_so(world):
    world.dns()
    world.change = lambda zone, action: "lost-made" if zone == PARENT_ID and action == "DELETE" else "ok"
    ask = world.ask
    world.ask = lambda server, name, kind: None if kind == "NS" else ask(server, name, kind)   # they still refer, or do not answer
    with pytest.raises(mp.Refused, match="NOT CONFIRMED: the delegation at .* reads as deleted in Route 53's listing, but its change did not read "
                                         "INSYNC and not every name server of the production zone says the name is not delegated"):
        world.remove()
    assert world.child() is not None and "removed" not in world.state()
    world.ask = ask
    world.remove()
    assert world.child() is None and world.state()["removed"]


def test_a_run_that_is_being_removed_does_not_create_again(world):
    world.dns()
    world.delete_zone = "denied"
    with pytest.raises(mp.Refused):
        world.remove()
    calls = len(world.calls)
    with pytest.raises(mp.Refused, match="is removed or being removed; finish with --remove"):
        world.dns()
    assert not any(c[1] in ("create-hosted-zone", "change-resource-record-sets") for c in world.calls[calls:])


def test_the_production_zone_only_ever_sees_the_runs_own_ns_record(world):
    world.dns()
    world.remove()
    name = world.state()["zone"]["name"]
    for call in world.changes(PARENT_ID):
        (one,) = json.loads(call[call.index("--change-batch") + 1])["Changes"]
        assert (one["ResourceRecordSet"]["Name"], one["ResourceRecordSet"]["Type"]) == (name, "NS") and one["Action"] in ("CREATE", "DELETE")
    assert len(world.changes(PARENT_ID)) == 2
    source = (ROOT / "deploy" / "aws" / "measure_parked.py").read_text()
    assert "UPSERT" not in source and source.count('"change-resource-record-sets"') == 1


def test_a_state_file_that_cannot_be_read_stops_everything(world):
    world.path.parent.mkdir(parents=True)
    for text in ("not json", json.dumps({"v": 3, "run": "ab" * 6}), json.dumps({"v": 2, "run": "../x"}), json.dumps([])):
        world.path.write_text(text)
        for run in (world.dns, world.remove, lambda: mp.status(world.ask, world.look)):
            with pytest.raises(mp.Refused, match="nothing was changed"):
                run()
    assert world.calls == []


def test_status_only_reads(world, capsys):
    mp.status(world.ask, world.look)
    assert "no run: no state file" in capsys.readouterr().out and world.calls == []
    world.dns()
    calls = len(world.calls)
    mp.status(world.ask, world.look)
    out = capsys.readouterr().out
    assert "its records beyond the apex's own:\n  TXT TTL 60" in out and "the delegation at" in out
    assert {c[1] for c in world.calls[calls:]} <= {"list-hosted-zones", "list-hosted-zones-by-name", "list-resource-record-sets", "get-hosted-zone"}


def test_a_resolvers_answer_is_read_by_its_header(monkeypatch):
    name, value = "origin.mabcdef012345.testrobin.ai.", '"v=1 rev=0 owner=setup-0123456789abcdef mode=parked target=none"'

    def out(status, lines):
        return "\n".join([";; Got answer:", f";; ->>HEADER<<- opcode: QUERY, status: {status}, id: 18138",
                          ";; flags: qr rd ra; QUERY: 1, ANSWER: 1, AUTHORITY: 0, ADDITIONAL: 1", "", *lines]) + "\n"

    class Done:
        returncode, stdout = 0, out("NOERROR", [";; ANSWER SECTION:", f"{name} 60\tIN\tTXT\t{value}"])
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return Done
    monkeypatch.setattr(mp.subprocess, "run", run)
    assert mp.resolve(name) == [value] and "+norecurse" not in seen["cmd"] and seen["cmd"][-1] == "@1.1.1.1"
    Done.stdout = out("NXDOMAIN", [])
    assert mp.resolve(name) == []
    Done.stdout = out("SERVFAIL", [])
    assert mp.resolve(name) is None
    Done.stdout = ""
    assert mp.resolve(name) is None
    monkeypatch.setattr(mp.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert mp.resolve(name) is None


def test_the_whole_zone_is_read_as_one_page_that_says_it_is_whole(world):
    """The first live run, 2026-12-01: with the CLI's own pagination a complete listing has no IsTruncated, and the
    reader refused it. It asks for one page of Route 53's own answer now, and still refuses a page that is not the whole."""
    world.dns()
    zone = world.child()
    assert [s["Type"] for s in mp.whole_zone(zone)] == ["NS", "SOA", "TXT"]
    call = world.by("route53 list-resource-record-sets")[-1]
    assert "--no-paginate" in call and "--max-items" not in call and "--start-record-name" not in call
    world.zones[zone]["sets"] += [rr(f"n{i}.{world.zones[zone]['name']}", "TXT", ['"x"']) for i in range(120)]
    with pytest.raises(mp.Refused, match="the run's zone's records did not read as one whole list"):
        mp.whole_zone(zone)                                          # more than one page: not concluded from
    world.fail["route53 list-resource-record-sets"] = (0, json.dumps({"ResourceRecordSets": []}), "")
    with pytest.raises(mp.Refused, match="did not read as one whole list"):
        mp.whole_zone(zone)                                          # an answer that does not say whether it is whole


def test_main_and_the_make_target(world, capsys):
    assert mp.main([]) == 2 and mp.main(["--run"]) == 2 and mp.main(["--resolve", "zone"]) == 2 and mp.main(["--resolve"]) == 2
    assert mp.main(["--resolve", "delegation"]) == 2 and mp.main(["--resolve", "delegation", "--attest", "only a reason"]) == 2
    assert ("usage: measure_parked.py --dns|--pilot|--trial <kind> [--unprimed]|--status|--remove|--resolve delegation|routing|address|bucket|soa (<change id> | --attest "
            "<reason> <evidence>)") in capsys.readouterr().err
    assert mp.main(["--resolve", "delegation", "/change/C1"]) == 1 and "REFUSED: no run" in capsys.readouterr().err
    assert mp.main(["--resolve", "routing", "--attest", "a reason", "its evidence"]) == 1 and "REFUSED: no run" in capsys.readouterr().err
    world.create = "denied"
    assert mp.main(["--dns"]) == 1 and "REFUSED: the run's zone is not there after the create" in capsys.readouterr().err
    assert world.changes() == []
    makefile = (ROOT / "Makefile").read_text()
    assert "\nmeasure-parked:\n\tpython3 -I deploy/aws/measure_parked.py $(ARGS)\n" in makefile
