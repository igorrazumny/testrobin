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
        return 0, json.dumps({"ChangeInfo": {"Id": f"/change/C{self.changes_made:012d}", "Status": "PENDING"}}), ""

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
            return 0, json.dumps({"HostedZone": self.held(zid), "DelegationSet": {"NameServers": CHILD_SERVERS}}), ""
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
            return 0, json.dumps({"ResourceRecordSets": sets, "IsTruncated": False, "MaxItems": "300"}), ""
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
            return 0, json.dumps({"ChangeInfo": {"Id": after("--id"), "Status": "INSYNC" if self.insync else "PENDING"}}), ""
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
                                                       "create": {"sent_at": world.wall, "change": None, "synced": False}}
    assert seen["zone"] == {"name": f"m{run}.testrobin.ai.", "reference": f"testrobin-measure-parked-{run}",
                            "create": {"sent_at": world.wall, "change": None, "synced": False}}, "sent, on disk, before the create"
    (create,) = world.by("route53 create-hosted-zone")
    assert create[create.index("--caller-reference") + 1] == f"testrobin-measure-parked-{run}"
    # the one change to the production zone: a CREATE of the NS record set at the run's own name
    (to_parent,) = world.changes(PARENT_ID)
    delegation = rr(f"m{run}.testrobin.ai.", "NS", [f"{s}." for s in sorted(CHILD_SERVERS)])
    assert json.loads(to_parent[to_parent.index("--change-batch") + 1])["Changes"] == [{"Action": "CREATE", "ResourceRecordSet": delegation}]
    sent = {"sent_at": world.wall, "change": None, "synced": False, "seen": False}
    assert seen["changes"][0]["sets"]["delegation"] == {"zone": PARENT_ID, "set": delegation, "create": sent, "delete": None}
    assert state["sets"]["delegation"]["create"] == {"sent_at": world.wall, "change": "/change/C000000000001", "synced": True, "seen": True}
    assert state["pending"] == {}
    assert world.zones[PARENT_ID]["sets"][:4] == json.loads(parent_before) and world.zones[PARENT_ID]["sets"][4:] == [delegation]
    # the measurement name: a routing record in the origin name's form, and no address
    (to_child,) = world.changes(child)
    routing = json.loads(to_child[to_child.index("--change-batch") + 1])["Changes"][0]["ResourceRecordSet"]
    assert routing == rr(f"origin.m{run}.testrobin.ai.", "TXT", [state["routing"]["value"]]) and mp.origin.BOOT.fullmatch(state["routing"]["value"])
    assert seen["changes"][1]["routing"] == state["routing"], "the value was on disk before it was sent"
    assert seen["changes"][1]["sets"]["routing"]["create"] == sent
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
    assert sorted(pending) == ["/change/C000000000001", "/change/C000000000002"] and "CREATE NS at" in pending["/change/C000000000001"]
    assert world.state()["sets"]["delegation"]["create"]["synced"] is False
    mp.status(lambda *a: world.ask(*a), lambda *a: world.look(*a))
    assert "a change this run knows as not yet INSYNC: /change/C000000000001" in capsys.readouterr().out
    world.insync = True
    world.dns()
    assert world.state()["pending"] == {} and len(world.changes()) == 2 and "DONE" in capsys.readouterr().out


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


def test_a_zone_create_with_an_unknown_outcome_is_not_called_gone_while_it_can_still_take_effect(world):
    world.create = "lost"
    with pytest.raises(mp.Refused):
        world.dns()
    z = world.state()["zone"]
    with pytest.raises(mp.Refused, match="UNRESOLVED: the create of the run's zone was sent and the zone is not there; the request can "
                                         "still take effect until"):
        world.remove()
    assert "removed" not in world.state()
    world.make_zone(z["name"], z["reference"])                       # the delayed request takes effect after all
    world.remove()
    assert world.child() is None and world.state()["removed"], "found by its reference and deleted"
    late = Account()
    world.zones, world.calls, world.create = late.zones, [], "lost"
    world.path.unlink()
    with pytest.raises(mp.Refused):
        world.dns()
    world.wall += mp.EXPIRY - 1
    with pytest.raises(mp.Refused, match="UNRESOLVED"):
        world.remove()
    world.wall += 2                                                  # past the time AWS accepts the signed request
    world.remove()
    assert world.state()["removed"]


def test_the_runs_zone_is_kept_while_its_delegations_create_can_still_take_effect(world):
    world.change = lambda zone, action: "lost" if zone == PARENT_ID and action == "CREATE" else "ok"
    with pytest.raises(mp.Refused, match="whether the request still takes effect is not known"):
        world.dns()
    create = world.state()["sets"]["delegation"]["create"]
    assert create["seen"] is False and create["sent_at"] == world.wall
    with pytest.raises(mp.Refused, match="UNRESOLVED: the delegation's create was sent and m[0-9a-f]{12}.testrobin.ai. reads empty; the request can "
                                         "still take effect until (.|\n)*the run's zone Z0CHILD1 is kept: its delegation is not confirmed gone"):
        world.remove()
    assert world.child() is not None and world.by("route53 delete-hosted-zone") == [] and "removed" not in world.state()
    world.apply(*world.delayed)                                      # the delayed create takes effect
    world.change = "ok"
    world.remove()
    assert world.child() is None and len(world.zones[PARENT_ID]["sets"]) == 4 and world.state()["removed"]
    assert len(world.changes(PARENT_ID)) == 2, "the lost create, then the delete of what it made"


def test_after_the_expiry_an_unresolved_delegation_create_no_longer_keeps_the_zone(world):
    world.change = lambda zone, action: "lost" if zone == PARENT_ID and action == "CREATE" else "ok"
    with pytest.raises(mp.Refused):
        world.dns()
    world.change, world.wall = "ok", world.wall + mp.EXPIRY + 1
    world.remove()
    assert world.child() is None and world.state()["removed"]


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
    for text in ("not json", json.dumps({"v": 2, "run": "ab" * 6}), json.dumps({"v": 1, "run": "../x"}), json.dumps([])):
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


def test_main_and_the_make_target(world, capsys):
    assert mp.main([]) == 2 and mp.main(["--run"]) == 2 and "usage: measure_parked.py --dns|--status|--remove" in capsys.readouterr().err
    world.create = "denied"
    assert mp.main(["--dns"]) == 1 and "REFUSED: the run's zone is not there after the create" in capsys.readouterr().err
    assert world.changes() == []
    makefile = (ROOT / "Makefile").read_text()
    assert "\nmeasure-parked:\n\tpython3 -I deploy/aws/measure_parked.py $(ARGS)\n" in makefile
