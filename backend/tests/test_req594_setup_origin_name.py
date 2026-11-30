"""REQ-594 clause 6 (the origin name plan, sections 2, 3 and 5): make setup-origin-name.

deploy/aws/setup_origin_name.py is loaded as it is. The aws command is a zone that answers as Route 53 does (read
live, read-only, on 2026-11-30): a listing that starts at a name gives that name's record sets and then the next names
in the zone's order, with IsTruncated and NextRecordName; a CREATE over an existing set and a DELETE that does not
match are refused with InvalidChangeBatch; a change is PENDING before it is INSYNC. The zone's name servers are a
function given to the script.
"""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ZONE_ID = "Z0123456789EXAMPLE001"
NAME = "origin.app.testrobin.ai."
SERVERS = ["ns-170.awsdns-21.com", "ns-1027.awsdns-00.org"]
LEASE = "ab" * 16


def load():
    spec = importlib.util.spec_from_file_location("setup_origin_name", ROOT / "deploy" / "aws" / "setup_origin_name.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


origin = load()
VALUE = '"v=1 rev=0 owner=setup-0123456789abcdef mode=parked target=none"'
OURS = {"Name": NAME, "Type": "TXT", "TTL": 60, "ResourceRecords": [{"Value": VALUE}]}
MARK = "/testrobin/origin/handed-over"
AFTER = [{"Name": "architecture.testrobin.ai.", "Type": "CNAME", "TTL": 500, "ResourceRecords": [{"Value": "d1.cloudfront.net"}]},
         {"Name": "www.testrobin.ai.", "Type": "CNAME", "TTL": 500, "ResourceRecords": [{"Value": "d2.cloudfront.net"}]}]


def said(code, operation, text="refused"):
    return 254, "", f"\naws: [ERROR]: An error occurred ({code}) when calling the {operation} operation: {text}\n"


def rrset(kind, value, ttl=60, **more):
    return {"Name": NAME, "Type": kind, "TTL": ttl, "ResourceRecords": [{"Value": value}], **more}


class Zone:
    def __init__(self, *sets):
        self.sets, self.calls, self.fail = list(sets), [], {}
        self.zones = [{"Id": f"/hostedzone/{ZONE_ID}", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}}]
        self.change = "ok"      # ok | lost-made | lost | retried (made, then told it exists) | denied | raced | beside
        self.mark = False       # the cutover's hand-over mark: False | True | an answer of a failed read
        self.pending, self.truncated_key = 1, True
        self.on_listing = lambda: None   # what happens while the name's record sets are being read
        self.servers = SERVERS

    def changes(self):
        return [c for c in self.calls if c[:2] == ["route53", "change-resource-record-sets"]]

    def apply(self, batch):
        (one,) = batch["Changes"]
        wanted, key = one["ResourceRecordSet"], lambda s: (s["Name"], s["Type"])   # noqa: E731
        same = [s for s in self.sets if key(s) == key(wanted)]
        if one["Action"] == "CREATE":
            if same:
                return said("InvalidChangeBatch", "ChangeResourceRecordSets", "[Tried to create resource record set but it already exists]")
            self.sets.append(wanted)
        elif one["Action"] == "DELETE":
            if same != [wanted]:
                return said("InvalidChangeBatch", "ChangeResourceRecordSets", "[Tried to delete resource record set but the values provided do not match the current values]")
            self.sets.remove(wanted)
        else:
            raise AssertionError(f"an action the script must never send: {one['Action']}")
        return 0, json.dumps({"ChangeInfo": {"Id": "/change/C0123456789ABC", "Status": "PENDING"}}), ""

    def aws(self, *args):
        args = [a for a in args if a not in ("--output", "json")]
        cmd, self.calls = " ".join(args[:2]), self.calls + [list(args)]
        after = lambda flag: args[args.index(flag) + 1]   # noqa: E731
        if cmd in self.fail:
            return self.fail[cmd]
        if cmd == "ssm get-parameter":
            assert after("--name") == MARK
            if self.mark is True:
                return 0, json.dumps(MARK), ""
            return said("ParameterNotFound", "GetParameter") if self.mark is False else self.mark
        if cmd == "route53 list-hosted-zones":
            return 0, json.dumps({"HostedZones": self.zones}), ""
        if cmd == "route53 get-hosted-zone":
            assert after("--id") == ZONE_ID
            return 0, json.dumps({"HostedZone": {"Id": f"/hostedzone/{ZONE_ID}"}, "DelegationSet": {"NameServers": self.servers}}), ""
        if cmd == "route53 list-resource-record-sets":
            assert after("--hosted-zone-id") == ZONE_ID and after("--start-record-name") == NAME
            self.on_listing()
            here = sorted((s for s in self.sets if s["Name"] == NAME), key=lambda s: s["Type"])
            if "--start-record-type" in args:
                here = [s for s in here if s["Type"] >= after("--start-record-type")]
            rest, n = here + AFTER, int(after("--max-items"))
            answer = {"ResourceRecordSets": rest[:n], "MaxItems": str(n)}
            if self.truncated_key:
                answer["IsTruncated"] = len(rest) > n
            if len(rest) > n:
                answer.update(NextRecordName=rest[n]["Name"], NextRecordType=rest[n]["Type"])
            return 0, json.dumps(answer), ""
        if cmd == "route53 change-resource-record-sets":
            assert after("--hosted-zone-id") == ZONE_ID
            batch = json.loads(after("--change-batch"))
            if self.change == "denied":
                return said("AccessDenied", "ChangeResourceRecordSets")
            if self.change == "lost":
                return 1, "", "TimeoutExpired"
            if self.change == "raced":
                self.sets.append(rrset("A", "203.0.113.7"))
                self.sets.append(rrset("TXT", f'"v=1 rev=1 owner={LEASE} mode=live target=203.0.113.7"'))
            if self.change == "beside":     # another writer adds an address while this run's CREATE goes through
                self.sets.append(rrset("A", "203.0.113.7"))
            answer = self.apply(batch)
            if self.change == "lost-made":
                return 1, "", "TimeoutExpired"
            if self.change == "retried":
                return self.apply(batch)
            return answer
        if cmd == "route53 get-change":
            assert after("--id") == "/change/C0123456789ABC"
            self.pending -= 1
            return 0, json.dumps({"ChangeInfo": {"Id": after("--id"), "Status": "PENDING" if self.pending >= 0 else "INSYNC"}}), ""
        raise AssertionError(f"a call the stand-in does not know: {cmd}")


class Clock:
    def __init__(self):
        self.now = 0.0

    def pause(self, seconds):
        self.now += seconds

    def __call__(self):
        return self.now


@pytest.fixture
def world(monkeypatch):
    def make(*sets):
        zone = Zone(*sets)
        monkeypatch.setattr(origin.aws_, "aws", zone.aws)
        monkeypatch.setattr(origin, "new_value", lambda: VALUE)
        zone.clock = Clock()
        zone.ask = lambda server: [s["ResourceRecords"][0]["Value"] for s in zone.sets if s["Name"] == NAME and s["Type"] == "TXT"]
        zone.setup = lambda: origin.setup(zone.clock.pause, zone.clock, lambda server: zone.ask(server))
        zone.remove = lambda: origin.remove(zone.clock.pause, zone.clock, lambda server: zone.ask(server))
        return zone
    return make


def test_nothing_at_the_name_one_create_of_the_exact_record_then_read_back_and_served(world, capsys):
    zone = world()
    zone.setup()
    (call,) = zone.changes()
    batch = json.loads(call[call.index("--change-batch") + 1])
    assert batch["Changes"] == [{"Action": "CREATE", "ResourceRecordSet": OURS}]
    assert zone.sets == [OURS]
    out = capsys.readouterr().out
    assert "CREATED, as Route 53's listing reads" in out and "DONE: the origin name has its routing record (revision 0, parked) and no address" in out
    assert "[routing revision 0, owner setup-0123456789abcdef, parked, target none]" in out
    assert zone.clock.now > 0, "it waited while the change was pending"
    assert [c[:2] for c in zone.calls].index(["route53", "get-change"]) < len(zone.calls) - 2, "in sync is asked before the read-back"


def test_a_second_run_changes_nothing(world, capsys):
    zone = world(dict(OURS))
    zone.setup()
    assert zone.changes() == [] and "a setup record is already there, alone; nothing to do" in capsys.readouterr().out


OTHERS = {
    "an address": [rrset("A", "203.0.113.7")],
    "an address beside the record": [rrset("A", "203.0.113.7"), dict(OURS)],
    "a setup record that names an address": [rrset("TXT", '"v=1 rev=0 owner=setup-0123456789abcdef mode=parked target=203.0.113.7"')],
    "the first plan's form": [rrset("TXT", '"v=1 rev=0 owner=setup target=parked"')],
    "a higher revision": [rrset("TXT", f'"v=1 rev=3 owner={LEASE} mode=parked target=none"')],
    "a setup owner at a higher revision": [rrset("TXT", '"v=1 rev=1 owner=setup-0123456789abcdef mode=parked target=none"')],
    "another TTL": [rrset("TXT", VALUE, ttl=300)],
    "the value without its quotes": [rrset("TXT", VALUE.strip('"'))],
    "two values": [{**OURS, "ResourceRecords": [OURS["ResourceRecords"][0], {"Value": '"x"'}]}],
    "no values": [{**OURS, "ResourceRecords": []}],
    "a weighted set": [rrset("TXT", VALUE, SetIdentifier="a", Weight=1)],
    "an alias": [{"Name": NAME, "Type": "A", "AliasTarget": {"DNSName": "d1.cloudfront.net.", "HostedZoneId": "Z2", "EvaluateTargetHealth": False}}],
    "another type": [rrset("CNAME", "example.org.")],
}


@pytest.mark.parametrize("what", sorted(OTHERS))
def test_anything_else_at_the_name_is_refused_and_nothing_is_changed(world, what):
    zone = world(*OTHERS[what])
    before = json.dumps(zone.sets)
    with pytest.raises(origin.Refused, match="something else is at origin.app.testrobin.ai., so nothing was changed"):
        zone.setup()
    with pytest.raises(origin.Refused, match="not a setup record alone, so nothing was removed"):
        zone.remove()
    assert zone.changes() == [] and json.dumps(zone.sets) == before


def test_a_lost_answer_is_settled_by_reading_made_or_not(world, capsys):
    made = world()
    made.change = "lost-made"
    made.setup()
    assert made.sets == [OURS] and "the batch's answer settles nothing" in capsys.readouterr().out
    lost = world()
    lost.change = "lost"
    with pytest.raises(origin.Refused, match="after the CREATE the origin name reads as:\n  nothing\nwhether the batch was "
                                             "applied is not known: a request without an answer can still take effect"):
        lost.setup()
    assert len(lost.changes()) == 1, "it does not try again by itself"
    assert len([c for c in lost.calls if c[:2] == ["route53", "list-resource-record-sets"]]) == 1 + origin.SETTLE


def test_a_refusal_after_a_retried_attempt_that_made_the_record_is_read_as_made(world):
    zone = world()
    zone.change = "retried"     # the CLI's own second attempt is told the record exists
    zone.setup()
    assert zone.sets == [OURS]


def test_a_denied_create_and_a_lost_race_are_refused_with_what_is_there(world):
    denied = world()
    denied.change = "denied"
    with pytest.raises(origin.Refused, match="reads as:\n  nothing"):
        denied.setup()
    raced = world()
    raced.change = "raced"      # between this run's reading and its batch another owner wrote the name
    with pytest.raises(origin.Refused, match=r"routing revision 1, owner abab"):
        raced.setup()
    assert not any(s == OURS for s in raced.sets), "Route 53 refused the CREATE over the other owner's record"


def test_an_address_added_beside_the_record_meanwhile_is_reported_and_left_alone(world):
    zone = world()
    zone.change = "beside"      # a CREATE of the TXT set does not exclude another type at the name
    with pytest.raises(origin.Refused, match=r"A TTL 60: 203.0.113.7\n(.|\n)*Route 53 accepted the batch as /change/C0123456789ABC; "
                                             r"nothing was repaired or removed"):
        zone.setup()
    assert len(zone.changes()) == 1 and sorted(s["Type"] for s in zone.sets) == ["A", "TXT"]


def test_after_the_handover_nothing_is_created_or_removed(world, capsys):
    for sets in ([], [dict(OURS)], [rrset("TXT", f'"v=1 rev=4 owner={LEASE} mode=parked target=none"')]):
        zone = world(*sets)
        zone.mark = True
        for run, word in ((zone.setup, "creates"), (zone.remove, "removes")):
            with pytest.raises(origin.Refused, match=f"handed over to the reconciler .* so this script {word} nothing: a name "
                                                     "that is missing or wrong now is an incident, not a fresh install"):
                run()
        assert [c[:2] for c in zone.calls] == [["ssm", "get-parameter"]] * 2, "nothing of Route 53 was even read"
        origin.status(zone.ask)
        assert f"the hand-over mark {MARK} is THERE: the reconciler owns the name" in capsys.readouterr().out


@pytest.mark.parametrize("answer", [said("AccessDeniedException", "GetParameter"), said("ParameterNotFound", "GetParameters"),
                                    (254, "", "\naws: [ERROR]: An error occurred (AccessDenied) when calling the GetParameter operation: "
                                               "user ParameterNotFound is not allowed\n"), (1, "", "TimeoutExpired")])
def test_a_mark_that_cannot_be_read_is_not_taken_for_no_mark(world, answer):
    zone = world()
    zone.mark = answer
    for run in (zone.setup, zone.remove, lambda: origin.status(zone.ask)):
        with pytest.raises(origin.Refused, match="the hand-over mark /testrobin/origin/handed-over could not be read"):
            run()
    assert zone.changes() == []


def test_every_created_record_carries_a_token_of_its_own(monkeypatch):
    monkeypatch.undo()
    first, second = origin.new_value(), origin.new_value()
    assert first != second and origin.BOOT.fullmatch(first) and origin.BOOT.fullmatch(second) and origin.FORM.fullmatch(first)


@pytest.mark.parametrize("zones,why", [
    ([], "0 hosted zones are named"),
    ([{"Id": "/hostedzone/ZA", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}},
      {"Id": "/hostedzone/ZB", "Name": "testrobin.ai.", "Config": {"PrivateZone": True}}], "2 hosted zones are named"),
    ([{"Id": "/hostedzone/ZA", "Name": "testrobin.ai.", "Config": {"PrivateZone": True}}], "did not read as a public zone"),
    ([{"Id": "/hostedzone/ZA", "Name": "testrobin.ai.", "Config": {}}], "did not read as a public zone"),
    ([{"Id": "ZA", "Name": "testrobin.ai.", "Config": {"PrivateZone": False}}], "did not read as a public zone"),
    ([{"Id": "/hostedzone/ZA", "Name": "app.testrobin.ai.", "Config": {"PrivateZone": False}}], "0 hosted zones are named"),
])
def test_the_zone_must_be_the_one_public_zone_of_that_name(world, zones, why):
    zone = world()
    zone.zones = zones
    for run in (zone.setup, zone.remove, lambda: origin.status(zone.ask)):
        with pytest.raises(origin.Refused, match=why):
            run()
    assert zone.changes() == []


@pytest.mark.parametrize("cmd,answer,why", [
    ("route53 list-hosted-zones", said("AccessDenied", "ListHostedZones"), "the hosted zones could not be read"),
    ("route53 list-hosted-zones", (0, json.dumps({"HostedZones": [], "IsTruncated": True}), ""), "one whole list"),
    ("route53 list-hosted-zones", (0, "not json", ""), "not a JSON object"),
    ("route53 list-resource-record-sets", said("Throttling", "ListResourceRecordSets"), "the record sets at the origin name could not be read"),
    ("route53 list-resource-record-sets", (0, json.dumps({"ResourceRecordSets": None, "IsTruncated": False}), ""), "did not read as a list"),
    ("route53 list-resource-record-sets", (0, json.dumps({"ResourceRecordSets": [AFTER[0], OURS], "IsTruncated": False}), ""), "out of order"),
])
def test_a_read_that_fails_is_unreadable_never_absent(world, cmd, answer, why):
    zone = world()
    zone.fail[cmd] = answer
    for run in (zone.setup, zone.remove, lambda: origin.status(zone.ask)):
        with pytest.raises(origin.Refused, match=why):
            run()
    assert zone.changes() == []


def test_a_listing_that_does_not_say_whether_it_is_whole_is_refused(world):
    zone = world()
    zone.truncated_key = False
    with pytest.raises(origin.Refused, match="does not say whether it is whole"):
        zone.setup()
    assert zone.changes() == []


def test_the_next_names_of_the_zone_are_not_taken_for_the_origin_name(world):
    zone = world()
    assert origin.at_name(ZONE_ID) == [] and origin.state([]) == "nothing"
    answer = json.loads(zone.aws("route53", "list-resource-record-sets", "--hosted-zone-id", ZONE_ID,
                                 "--start-record-name", NAME, "--max-items", "1")[1])
    assert answer["ResourceRecordSets"][0]["Name"] == "architecture.testrobin.ai." and answer["IsTruncated"] is True


def test_a_listing_that_pages_inside_the_name_is_read_to_its_end(world, monkeypatch):
    monkeypatch.setattr(origin, "PAGE", 1)
    zone = world(dict(OURS), rrset("A", "203.0.113.7"), rrset("AAAA", "2001:db8::7"))
    assert [s["Type"] for s in origin.at_name(ZONE_ID)] == ["A", "AAAA", "TXT"]
    with pytest.raises(origin.Refused, match="something else"):
        zone.setup()
    monkeypatch.setattr(origin, "PAGES", 2)
    with pytest.raises(origin.Refused, match="more than 2 record sets"):
        origin.at_name(ZONE_ID)


def test_a_change_that_never_reads_in_sync_is_not_done_although_the_listing_and_the_servers_show_it(world, capsys):
    zone = world()
    zone.pending = 10 ** 6
    with pytest.raises(origin.Refused, match="NOT CONFIRMED: the record is there in Route 53's listing, which also shows pending "
                                             "changes, but Route 53 did not say the change is INSYNC. Nothing is wrong yet"):
        zone.setup()
    out = capsys.readouterr().out
    assert "did not say INSYNC within 180 s" in out and "DONE" not in out and zone.sets == [OURS]
    assert zone.clock.now >= origin.SYNC_SECONDS
    zone.setup()        # the same command again: no change, and every name server gives the value
    assert len(zone.changes()) == 1 and "DONE: the origin name has its routing record" in capsys.readouterr().out


def test_done_needs_the_value_from_every_name_server(world, capsys):
    wrong = world()
    wrong.ask = lambda server: [] if server == SERVERS[1] else [VALUE]
    with pytest.raises(origin.Refused, match="NOT CONFIRMED: the record is there .* but not every name server gives it"):
        wrong.setup()
    out = capsys.readouterr().out
    assert wrong.sets == [OURS] and f"{SERVERS[1]}: no TXT record" in out and "DONE" not in out
    one = world()
    one.ask = lambda server: None if server == SERVERS[0] else [VALUE]     # a server that cannot be asked is not agreement
    with pytest.raises(origin.Refused, match="NOT CONFIRMED"):
        one.setup()
    assert f"{SERVERS[0]}: no authoritative answer" in capsys.readouterr().out
    one.ask = lambda server: [VALUE]
    one.setup()
    assert len(one.changes()) == 1 and "DONE" in capsys.readouterr().out
    both = world()
    both.pending, both.ask = 10 ** 6, lambda server: None
    with pytest.raises(origin.Refused, match="did not say the change is INSYNC and not every name server"):
        both.setup()
    odd = world()
    odd.servers = ["ns-1.example.org; rm"]
    with pytest.raises(origin.Refused, match="name servers could not be read"):
        odd.setup()


def test_a_mark_that_appears_after_the_first_reading_still_stops_the_change(world):
    for sets, run in (([], "setup"), ([dict(OURS)], "remove")):
        zone = world(*sets)
        zone.on_listing = lambda zone=zone: setattr(zone, "mark", True)     # the cutover writes its mark meanwhile
        with pytest.raises(origin.Refused, match="handed over to the reconciler"):
            getattr(zone, run)()
        assert zone.changes() == [] and len([c for c in zone.calls if c[:2] == ["ssm", "get-parameter"]]) == 2


@pytest.mark.parametrize("sets,line", [
    ([], "nothing is at origin.app.testrobin.ai."),
    ([dict(OURS)], "a setup record is at origin.app.testrobin.ai., alone"),
    ([rrset("A", "203.0.113.7"), rrset("TXT", f'"v=1 rev=7 owner={LEASE} mode=live target=203.0.113.7"')],
     f"[routing revision 7, owner {LEASE}, live, target 203.0.113.7]"),
])
def test_status_only_reads(world, capsys, sets, line):
    zone = world(*sets)
    origin.status(zone.ask)
    assert line in capsys.readouterr().out
    assert {tuple(c[:2]) for c in zone.calls} == {("ssm", "get-parameter"), ("route53", "list-hosted-zones"),
                                                  ("route53", "list-resource-record-sets"), ("route53", "get-hosted-zone")}


def test_remove_deletes_the_exact_record_and_reads_that_it_is_gone(world, capsys):
    zone = world(dict(OURS))
    zone.remove()
    (call,) = zone.changes()
    assert json.loads(call[call.index("--change-batch") + 1])["Changes"] == [{"Action": "DELETE", "ResourceRecordSet": OURS}]
    assert zone.sets == [] and "REMOVED: nothing is at origin.app.testrobin.ai., and every name server says so" in capsys.readouterr().out
    zone.remove()
    out = capsys.readouterr().out
    assert len(zone.changes()) == 1 and "nothing to remove" in out and "CONFIRMED: nothing is at" in out and "REMOVED" not in out


def test_a_removal_is_not_confirmed_while_a_name_server_still_gives_the_record(world, capsys):
    zone = world(dict(OURS))
    zone.ask = lambda server: [VALUE] if server == SERVERS[0] else []
    with pytest.raises(origin.Refused, match="NOT CONFIRMED: the record is gone in Route 53's listing"):
        zone.remove()
    assert zone.sets == [] and "REMOVED" not in capsys.readouterr().out
    zone.ask = lambda server: None
    with pytest.raises(origin.Refused, match="NOT CONFIRMED"):
        zone.remove()
    assert len(zone.changes()) == 1


def test_a_removal_is_settled_by_reading_too(world):
    made = world(dict(OURS))
    made.change = "lost-made"
    made.remove()
    assert made.sets == []
    denied = world(dict(OURS))
    denied.change = "denied"
    with pytest.raises(origin.Refused, match="after the DELETE the origin name reads as:\n  TXT TTL 60"):
        denied.remove()
    assert denied.sets == [OURS]


def test_main_knows_three_modes_and_says_a_refusal(world, monkeypatch, capsys):
    assert origin.main(["--upsert"]) == 2 and "usage: setup_origin_name.py [--status|--remove]" in capsys.readouterr().err
    zone = world(rrset("A", "203.0.113.7"))
    assert origin.main([]) == 1 and "REFUSED: something else is at" in capsys.readouterr().err
    assert origin.main(["--remove"]) == 1 and zone.changes() == []


def answer(status="NOERROR", flags="qr aa", count=1, lines=None):
    """What dig prints with +noall +comments +answer (read from the real zone's servers on 2026-11-30)."""
    body = [f"{NAME}\t60\tIN\tTXT\t{VALUE}"] if lines is None else lines
    return "\n".join([";; Got answer:", f";; ->>HEADER<<- opcode: QUERY, status: {status}, id: 49953",
                      f";; flags: {flags}; QUERY: 1, ANSWER: {count}, AUTHORITY: 4, ADDITIONAL: 1", "", ";; OPT PSEUDOSECTION:",
                      "; EDNS: version: 0, flags:; udp: 4096", *([";; ANSWER SECTION:", *body, ""] if body else [])]) + "\n"


@pytest.mark.parametrize("out,rc,expected", [
    (answer(), 0, [VALUE]),
    (answer(lines=[f"{NAME} 60\tIN\tTXT\t{VALUE}"]), 0, [VALUE]),         # /usr/bin/dig 9.10.6: a space before the TTL
    (answer(lines=[f"{NAME}  60 IN  TXT {VALUE}"]), 0, [VALUE]),
    (answer(lines=[f"{NAME}\tsoon\tIN\tTXT\t{VALUE}"]), 0, None),
    (answer(lines=[f"{NAME}\t60\tIN\tTXT"]), 0, None),
    (answer("NXDOMAIN", count=0, lines=[]), 0, []),
    (answer(count=0, lines=[]), 0, []),                                   # the name exists, without a TXT record
    (answer("SERVFAIL", "qr", 0, []), 0, None),                           # exit status 0 and no lines: not an absence
    (answer("REFUSED", "qr", 0, []), 0, None),
    (answer("SERVFAIL", "qr aa", 0, []), 0, None),                        # a failure code is none, whatever its flags
    (answer("FORMERR", "qr aa"), 0, None),
    (answer(flags="qr", count=0, lines=[]), 0, None),                     # a referral: not this server's own answer
    (answer(flags="qr aa tc"), 0, None),
    (answer(count=2), 0, None),                                           # fewer lines than the answer's own count
    (answer(lines=[f"other.app.testrobin.ai.\t60\tIN\tTXT\t{VALUE}"]), 0, None),
    (answer(lines=[f"{NAME}\t60\tIN\tCNAME\texample.org."]), 0, None),
    (answer("NXDOMAIN"), 0, None),
    ("", 0, None),
    (";; connection timed out; no servers could be reached\n", 9, None),
    (answer(), 9, None),
])
def test_dig_takes_only_an_authoritative_answer_for_an_answer(monkeypatch, out, rc, expected):
    seen = {}

    class Done:
        returncode, stdout = rc, out

    def run(cmd, **kwargs):
        seen["cmd"] = cmd
        return Done

    monkeypatch.setattr(origin.subprocess, "run", run)
    assert origin.dig("ns-170.awsdns-21.com") == expected
    assert seen["cmd"][:5] == ["dig", "+norecurse", "+noall", "+comments", "+answer"] and "+short" not in seen["cmd"]
    assert seen["cmd"][-3:] == ["TXT", NAME, "@ns-170.awsdns-21.com"]
    monkeypatch.setattr(origin.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no dig")))
    assert origin.dig("x") is None


def test_the_script_and_the_make_target_say_the_same():
    source = (ROOT / "deploy" / "aws" / "setup_origin_name.py").read_text()
    assert origin.BOOT.fullmatch(VALUE) and origin.FORM.fullmatch(VALUE) and origin.record(VALUE) == OURS
    assert "UPSERT" not in source.replace("never UPSERT", ""), "the script never sends an UPSERT"
    assert source.count('"change-resource-record-sets"') == 1
    makefile = (ROOT / "Makefile").read_text()
    assert "\nsetup-origin-name:\n\tpython3 -I deploy/aws/setup_origin_name.py $(ARGS)\n" in makefile
    good = [f'"v=1 rev=12 owner={LEASE} mode=live target=203.0.113.7"', f'"v=1 rev=12 owner={LEASE} mode=parked target=none"',
            f'"v=1 rev=12 owner={LEASE} mode=parked target=203.0.113.7"']
    assert all(origin.FORM.fullmatch(v) and not origin.BOOT.fullmatch(v) for v in good)
    bad = [VALUE.replace("rev=0", "rev=01"), VALUE.replace("setup-", "Setup-"), VALUE + " ", VALUE.replace("v=1", "v=2"),
           VALUE.replace("rev=0", "rev=-1"), VALUE.strip('"'), VALUE.replace(" mode=parked", ""), VALUE.replace("abcdef", "abcde"),
           f'"v=1 rev=12 owner={LEASE} mode=live target=none"', f'"v=1 rev=12 owner={LEASE} target=none mode=parked"',
           VALUE.replace('none"', 'none extra=1"'), '"v=1 rev=0 owner=setup mode=parked target=none"']
    assert not any(origin.FORM.fullmatch(v) for v in bad)


@pytest.mark.parametrize("dig", ["/usr/bin/dig", "/opt/homebrew/bin/dig"])
def test_each_installed_dig_prints_an_answer_line_the_parser_reads(dig, monkeypatch):
    """The real program against a responder on this machine: no other machine is asked (
    the system's dig separates name and TTL by a space, and the stand-in above had only known tabs)."""
    import os
    import socket
    import struct
    import subprocess
    import threading
    if not os.access(dig, os.X_OK):
        pytest.skip(f"{dig} is not installed")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(10)
    text = VALUE.strip('"').encode()

    def serve():
        try:
            query, peer = sock.recvfrom(4096)
        except OSError:
            return
        end = 12 + query[12:].index(b"\0") + 5                       # the header, the name, type and class
        head = query[:2] + struct.pack(">HHHHH", 0x8400, 1, 1, 0, 0)   # an answer, authoritative, NOERROR
        rdata = bytes([len(text)]) + text
        sock.sendto(head + query[12:end] + b"\xc0\x0c" + struct.pack(">HHIH", 16, 1, 60, len(rdata)) + rdata, peer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    real = subprocess.run
    port = sock.getsockname()[1]
    monkeypatch.setattr(origin.subprocess, "run", lambda cmd, **kw: real([dig, "-p", str(port), "+noedns", *cmd[1:]], **kw))
    try:
        assert origin.dig("127.0.0.1") == [VALUE]
    finally:
        thread.join(5)
        sock.close()

