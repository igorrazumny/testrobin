"""REQ-594 clause 6 (the parked measurement plan, section 15): the SOA trials of the
parked measurement, make measure-parked ARGS='--trial soa-low' and 'soa-back', the washout they impose on wake and
cache, and what --resolve soa, --status and --remove do about an SOA change.

The simulation is the trial-run suite's (one clock; the pilot suite's account). Added here: Route 53's answer to the
one two-change batch (applied, refused, lost, applied with its answer lost, acknowledged without an id), and the name
servers' own apex SOA with its record TTL and fields, which can lag behind the listing or differ per server.
"""
import importlib.util
import json
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("trial_runs", ROOT / "backend" / "tests" / "test_req594_measure_parked_trial_runs.py")
runs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runs)
world, sim = runs.world, runs.sim           # the fixtures: the account with a run's DNS and pilot, and the simulation
mp, pilot, dns_suite, part, BASE, record = runs.mp, runs.pilot, runs.dns_suite, runs.part, runs.BASE, runs.record
soa_part = mp.soa_part()


@pytest.fixture
def soa(sim, world, monkeypatch):
    world.soa_mode, world.lagging, world.servers_say, world.batches = "ok", False, {}, []
    inner = world.aws

    def aws(*args):
        a = [x for x in args if x not in ("--output", "json")]
        if a[:2] == ["route53", "change-resource-record-sets"]:
            batch = json.loads(a[a.index("--change-batch") + 1])
            if len(batch["Changes"]) == 2:
                world.calls.append(a)
                world.batches.append(batch)
                sets = world.zones[a[a.index("--hosted-zone-id") + 1]]["sets"]
                delete, create = batch["Changes"]
                assert (delete["Action"], create["Action"]) == ("DELETE", "CREATE"), "never an UPSERT"
                if world.soa_mode == "lost":
                    return 1, "", "TimeoutExpired"
                current = next(s for s in sets if s["Type"] == "SOA")
                if world.soa_mode == "refused" or current != delete["ResourceRecordSet"]:
                    return dns_suite.said("InvalidChangeBatch", "ChangeResourceRecordSets", "an apex SOA cannot be replaced like this")
                world.before_change = current
                sets[sets.index(current)] = create["ResourceRecordSet"]
                world.changes_made += 1
                change = f"/change/C{world.changes_made:012d}"
                world.comments[change] = batch.get("Comment")
                if world.soa_mode == "lost-made":
                    return 1, "", "TimeoutExpired"
                if world.soa_mode == "no-id":
                    return 0, "{}", ""
                return 0, json.dumps({"ChangeInfo": {"Id": change, "Status": "PENDING", "Comment": batch.get("Comment")}}), ""
        return inner(*args)
    monkeypatch.setattr(mp.aws_, "aws", aws)
    monkeypatch.setattr(mp, "aws_once", aws)
    real = sim.tools.observe

    def observe(server, name, kind):
        if kind != "SOA":
            return real(server, name, kind)
        if server in world.servers_say:
            return world.servers_say[server]
        zone = world.zones[world.child()]
        current = world.before_change if world.lagging else next(s for s in zone["sets"] if s["Type"] == "SOA")
        return {"rcode": "NOERROR", "authoritative": True, "truncated": False, "soa": None,
                "answers": [{"ttl": current["TTL"], "value": current["ResourceRecords"][0]["Value"]}]}
    sim.tools.observe = observe
    sim.soa = lambda kind: soa_part.trial(kind, sim.tools)
    sim.remove = lambda: mp.remove(sim.pause, lambda: sim.t, lambda *x: world.ask(*x), lambda: BASE + sim.t, observe=observe)
    return sim


def zone_soa(world):
    return next(s for s in world.zones[world.child()]["sets"] if s["Type"] == "SOA")


def entry(world):
    return world.state()["soa"]


def test_soa_low_and_back_are_one_exact_batch_each_and_a_confirmed_change_makes_its_event(soa, world):
    original = dict(zone_soa(world))
    soa.soa("soa-low")
    e, state = entry(world), world.state()
    (op,) = e["ops"]
    low = zone_soa(world)
    assert (low["TTL"], low["ResourceRecords"][0]["Value"].split()[6], soa_part.negative(low), soa_part.negative(original)) == (60, "60", 60, 900)
    assert low["ResourceRecords"][0]["Value"].split()[:6] == original["ResourceRecords"][0]["Value"].split()[:6], "every other field as it was"
    (batch,) = world.batches
    assert batch == {"Comment": op["marker"], "Changes": [{"Action": "DELETE", "ResourceRecordSet": original}, {"Action": "CREATE", "ResourceRecordSet": low}]}
    assert e["original"] == original and e["low"] == low and e["zone"]["id"] == world.child() and e["zone"]["reference"] == state["zone"]["reference"]
    assert (op["seq"], op["direction"], op["from"], op["to"], op["accepted"], op["confirmed_by"]) == (1, "low", original, low, True, "INSYNC")
    assert op["trial"] == state["trials"][0]["id"] and state["trials"][0]["ended"] == "valid" and state["pending"] == {} and op["synced"] is True
    (event,) = e["events"]
    assert (event["seq"], event["negative_before"], event["negative_after"], event["by"]) == (1, 900, 60, "INSYNC")
    assert e["barrier"]["clean_after"] == event["observed_at"] + 900 + 60
    lines = [x for x in record(world) if x["trial"] == op["trial"]]
    assert [x["line"] + ":" + str(x.get("phase")) for x in lines] == ["trial-start:None", "change:journalled", "change:answer", "trial-end:None"]
    assert lines[0]["intends"] == {"DELETE": original, "CREATE": low} and lines[-1]["outcome"] == "valid" and soa.probes == [], "no probe"
    soa.soa("soa-back")
    e = entry(world)
    assert zone_soa(world) == original and e["original"] == original and [o["direction"] for o in e["ops"]] == ["low", "back"]
    assert world.batches[1]["Changes"] == [{"Action": "DELETE", "ResourceRecordSet": low}, {"Action": "CREATE", "ResourceRecordSet": original}]
    assert [ev["negative_before"] for ev in e["events"]] == [900, 60] and len(world.batches) == 2


def test_a_setting_that_is_already_there_sends_nothing_and_makes_no_event(soa, world, capsys):
    soa.soa("soa-back")                                              # the original is what the zone holds
    assert "already at the requested setting" in capsys.readouterr().out
    assert world.batches == [] and "trials" not in world.state() and entry(world)["ops"] == [] and entry(world)["events"] == []
    soa.soa("soa-low")
    barrier = entry(world)["barrier"]
    soa.pause(50.0)
    soa.soa("soa-low")                                               # again, after its transition was confirmed
    assert len(world.batches) == 1 and len(entry(world)["ops"]) == 1 and len(entry(world)["events"]) == 1 and entry(world)["barrier"] == barrier
    assert len(world.state()["trials"]) == 1, "a no-op is no trial"


def test_a_zone_whose_original_is_already_low_gets_no_request(soa, world):
    runs.low_soa(world)
    soa.soa("soa-low")
    assert world.batches == [] and entry(world)["original"] == entry(world)["low"] and entry(world)["ops"] == []
    soa.soa("soa-back")
    assert world.batches == []


def test_a_refusal_is_kept_as_itself_and_stops_both_kinds_for_the_run(soa, world):
    world.soa_mode = "refused"
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial soa-low-1-.* is not a result \\(Route 53 refused the SOA replacement\\)"):
        soa.soa("soa-low")
    world.soa_mode = "ok"
    e = entry(world)
    (op,) = e["ops"]
    assert op["refused"]["code"] == "InvalidChangeBatch" and "an apex SOA cannot be replaced like this" in op["refused"]["text"] and op["accepted"] is False
    assert e["refused"]["seq"] == 1 and soa_part.open_soa(e) is None and e["events"] == [] and e["barrier"] is None
    for kind in ("soa-low", "soa-back"):
        with pytest.raises(mp.Refused, match="Route 53 refused the SOA's replacement earlier in this run .* the SOA trials do not run again"):
            soa.soa(kind)
    assert len(world.batches) == 1
    soa.trial("wake")                                                # nothing was changed: the probing trials go on, without a washout
    soa.sim_remove = soa.remove()
    assert world.state()["removed"]


def test_no_acknowledgement_is_unknown_stays_open_and_is_never_sent_again(soa, world):
    world.soa_mode = "lost"
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*the SOA's change is not confirmed; it stays the open SOA change"):
        soa.soa("soa-low")
    world.soa_mode = "ok"
    (op,) = entry(world)["ops"]
    assert (op["accepted"], op["seen"], op["confirmed"], op["change"]) == (False, False, False, None)
    for kind in ("soa-low", "soa-back"):
        with pytest.raises(mp.Refused, match="a change of the SOA is unresolved or still pending; nothing is sent"):
            soa.soa(kind)
    for kind in ("steady", "wake"):
        with pytest.raises(mp.Refused, match="a change of the SOA is unresolved or still pending; no trial starts"):
            soa.trial(kind)
    assert len(world.batches) == 1 and len(world.state()["trials"]) == 1
    with pytest.raises(mp.Refused, match="an attestation needs a reason and a reference to its evidence"):
        mp.resolve_create("soa", reason="", evidence="", who="igor", wall=lambda: BASE + soa.t)
    mp.resolve_create("soa", reason="the debug log shows the request never left", evidence="scratch/debug.log", who="igor", wall=lambda: BASE + soa.t)
    attested = entry(world)["ops"][0]["attested"]
    assert attested["action"] == "REPLACE" and attested["batch"] == [["DELETE", op["from"]], ["CREATE", op["to"]]] and attested["zone"] == world.child()
    soa.soa("soa-low")                                               # its own request, a new entry; the attested one is history
    ops = entry(world)["ops"]
    assert [bool(o.get("attested")) for o in ops] == [True, False] and ops[1]["seq"] == 2 and ops[1]["confirmed"] is True and len(world.batches) == 2


def test_a_change_applied_with_its_answer_lost_is_confirmed_only_by_every_name_servers_own_soa(soa, world):
    world.soa_mode, world.lagging = "lost-made", True
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*the SOA's change is not confirmed"):
        soa.soa("soa-low")
    world.soa_mode = "ok"
    (op,) = entry(world)["ops"]
    assert (op["accepted"], op["seen"], op["confirmed"]) == (False, True, False) and entry(world)["events"] == []
    with pytest.raises(mp.Refused, match="this change was accepted or has read as applied; an attestation that the request cannot take effect is not taken"):
        mp.resolve_create("soa", reason="a reason", evidence="its evidence", who="igor", wall=lambda: BASE + soa.t)
    world.lagging = False
    low = zone_soa(world)
    good = {"rcode": "NOERROR", "authoritative": True, "truncated": False, "soa": None, "answers": [{"ttl": 60, "value": low["ResourceRecords"][0]["Value"]}]}
    fields = low["ResourceRecords"][0]["Value"].split()
    for what, said in [("another record TTL", {**good, "answers": [{"ttl": 900, "value": good["answers"][0]["value"]}]}),
                       ("another MINIMUM", {**good, "answers": [{"ttl": 60, "value": " ".join(fields[:6] + ["86400"])}]}),
                       ("another serial", {**good, "answers": [{"ttl": 60, "value": " ".join(fields[:2] + ["2"] + fields[3:])}]}),
                       ("no answer", {"unknown": "timeout"}), ("not authoritative", {**good, "authoritative": False}),
                       ("truncated", {**good, "truncated": True}), ("a failure code", {**good, "rcode": "SERVFAIL"}),
                       ("no record", {**good, "answers": []}), ("two records", {**good, "answers": good["answers"] * 2})]:
        world.servers_say = {"ns-3.awsdns-03.com": said}
        with pytest.raises(mp.Refused, match="a change of the SOA is unresolved or still pending"):
            soa.trial("steady")
        assert entry(world)["ops"][0]["confirmed"] is False, what
    world.servers_say = {}
    soa.pause(40.0)
    soa.trial("steady")                                              # settled at this admission, by reading only
    e = entry(world)
    assert e["ops"][0]["confirmed_by"] == "every name server of the run's zone" and len(world.batches) == 1
    assert e["events"][0]["observed_at"] >= BASE + 40.0, "the event is dated when it was observed, never from the sending"
    assert world.state()["trials"][0]["ended"] == "incomplete", "the trial it belonged to stays as it ended"


def test_an_acknowledgement_without_a_usable_id_is_acceptance_and_cannot_be_attested_away(soa, world):
    world.soa_mode, world.lagging = "no-id", True
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*the SOA's change is not confirmed"):
        soa.soa("soa-low")
    (op,) = entry(world)["ops"]
    assert (op["accepted"], op["change"], op["confirmed"]) == (True, None, False)
    with pytest.raises(mp.Refused, match="this change was accepted or has read as applied"):
        mp.resolve_create("soa", reason="a reason", evidence="its evidence", who="igor", wall=lambda: BASE + soa.t)
    assert "accepted by Route 53 without a usable change id" in "\n".join(soa_part.status_lines(world.state(), lambda: BASE + soa.t))
    world.soa_mode, world.lagging = "ok", False
    soa.trial("steady")
    assert entry(world)["ops"][0]["confirmed_by"] == "every name server of the run's zone"


def test_a_known_change_that_is_pending_is_not_outvoted_and_insync_marks_the_soa_change(soa, world):
    world.insync = False
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*the SOA's change is not confirmed"):
        soa.soa("soa-low")
    op = entry(world)["ops"][0]
    assert op["change"] in world.state()["pending"] and op["seen"] is True and op["confirmed"] is False, "every name server agrees; Route 53 says PENDING"
    with pytest.raises(mp.Refused, match="still pending"):
        soa.trial("steady")
    soa.pause(100.0)
    world.insync = True
    soa.trial("steady")
    op, state = entry(world)["ops"][0], world.state()
    assert op["synced"] is True and op["confirmed_by"] == "INSYNC" and state["pending"] == {}, "the shared pending list marks the SOA's own operation"
    assert entry(world)["events"][0]["observed_at"] >= BASE + 100.0
    again = dict(entry(world)["events"][0])
    st = mp.load()
    assert soa_part.settle(st, st["soa"]["ops"][0], soa.tools) is True and st["soa"]["events"] == [again], "settling again adds no event and moves no time"


def test_a_recovered_id_is_bound_by_the_marker_and_an_unrelated_one_is_refused(soa, world):
    world.soa_mode, world.lagging = "lost-made", True
    with pytest.raises(mp.Refused, match="INCOMPLETE"):
        soa.soa("soa-low")
    world.soa_mode = "ok"
    op = entry(world)["ops"][0]
    (found,) = [i for i, comment in world.comments.items() if comment == op["marker"]]
    other = next(i for i, comment in world.comments.items() if comment != op["marker"])
    with pytest.raises(mp.Refused, match="does not carry this attempt's marker, so it is not this request's"):
        mp.resolve_create("soa", change=other, who="igor", wall=lambda: BASE + soa.t)
    world.insync = False
    mp.resolve_create("soa", change=found, who="igor", wall=lambda: BASE + soa.t)
    assert entry(world)["ops"][0]["change"] == found and found in world.state()["pending"]
    world.lagging = False
    with pytest.raises(mp.Refused, match="still pending"):
        soa.trial("steady")                                          # every server agrees; the known id is PENDING
    world.insync = True
    soa.trial("steady")
    assert entry(world)["ops"][0]["confirmed_by"] == "INSYNC"


def test_the_washout_is_the_latest_of_all_barriers_and_only_wake_and_cache_wait_for_it(soa, world):
    soa.soa("soa-low")
    first = entry(world)["barrier"]["clean_after"]
    with pytest.raises(mp.Refused, match="9[0-9][0-9] s of the washout are left .* a wake trial does not start before"):
        soa.trial("wake")
    with pytest.raises(mp.Refused, match="a cache trial does not start before"):
        soa.trial("cache")
    soa.trial("steady")                                              # needs no clean caches
    soa.soa("soa-back")                                              # the second transition's own barrier would be 60 + 60 s from here
    e = entry(world)
    assert len(e["events"]) == 2 and e["barrier"]["clean_after"] == first, "a later change does not shorten a wait that is still running"
    soa.t = first - BASE - 5.0
    with pytest.raises(mp.Refused, match="5 s of the washout are left"):
        soa.trial("wake")
    assert mp.load()["soa"]["barrier"]["clean_after"] == first, "the same after a reload"
    soa.t = first - BASE + 1.0
    soa.trial("wake")
    assert world.state()["trials"][-1]["ended"] == "valid"
    assert "the washout for wake and cache is over" in soa_part.status_lines(world.state(), lambda: BASE + soa.t)
    assert soa_part.washout_left({}, soa.tools) == 0.0


def test_a_later_barrier_that_is_later_does_move_the_gate(soa, world):
    runs.low_soa(world)                                              # the original is already low: 60 s
    st = mp.load()
    e = soa_part.begin(st, zone_soa(world))
    high = {**e["original"], "TTL": 900}
    high["ResourceRecords"] = [{"Value": " ".join(e["original"]["ResourceRecords"][0]["Value"].split()[:6] + ["900"])}]
    a = {"seq": 1, "direction": "low", "from": e["original"], "to": high, "confirmed": True, "confirmed_by": "INSYNC"}
    b = {"seq": 2, "direction": "back", "from": high, "to": e["original"], "confirmed": True, "confirmed_by": "INSYNC"}
    e["ops"] += [a, b]
    tools = part.Tools(wall=lambda: 1000.0)
    soa_part.note_event(st, a, "INSYNC", tools)
    assert e["barrier"]["clean_after"] == 1000.0 + 60 + 60
    soa_part.note_event(st, a, "INSYNC", part.Tools(wall=lambda: 5000.0))      # the same change again, later
    assert len(e["events"]) == 1 and e["events"][0]["observed_at"] == 1000.0 and e["barrier"]["clean_after"] == 1120.0, "one event a change; its first time stays"
    tools = part.Tools(wall=lambda: 1010.0)
    soa_part.note_event(st, b, "INSYNC", tools)
    assert e["barrier"]["clean_after"] == 1010.0 + 900 + 60 and "change 2" in e["barrier"]["reason"]


def test_a_gap_in_the_history_gets_a_kept_conservative_wait_from_when_it_was_found(soa, world):
    soa.soa("soa-low")
    soa.soa("soa-back")
    st = mp.load()
    st["soa"]["events"] = [ev for ev in st["soa"]["events"] if ev["seq"] == 2]     # the earlier event is missing; the later one is there
    st["soa"]["barrier"] = {"clean_after": BASE + soa.t + 120.0, "reason": "what the remaining event alone would give"}
    mp.save(st)
    soa.pause(200.0)                                                 # past that shorter wait
    found_at = BASE + soa.t
    with pytest.raises(mp.Refused, match="960 s of the washout are left \\(a conservative wait: the changes \\[1\\] have no propagation event"):
        soa.trial("wake")
    e = entry(world)
    (gap,) = e["gaps"]
    assert gap["changes_without_an_event"] == [1] and found_at <= gap["found_at"] < found_at + 1.0 and len(e["events"]) == 1, "no event is made up"
    kept = e["barrier"]["clean_after"]
    assert found_at + 960.0 <= kept < found_at + 961.0
    soa.pause(300.0)
    with pytest.raises(mp.Refused, match="6[0-9][0-9] s of the washout are left"):
        soa.trial("wake")
    assert entry(world)["barrier"]["clean_after"] == kept and entry(world)["gaps"] == [gap], "neither restarted nor shortened"
    st = mp.load()
    st["soa"]["barrier"] = {"clean_after": 0.0, "reason": "a number that lost the gap's wait"}
    mp.save(st)
    with pytest.raises(mp.Refused, match="6[0-9][0-9] s of the washout are left"):
        soa.trial("wake")                                            # the gap's own barrier is a retained fact too
    # a later gap is not excused by the first: another change is confirmed, and its event and barrier are lost
    soa.soa("soa-low")
    st = mp.load()
    assert [ev["seq"] for ev in st["soa"]["events"]] == [2, 3]
    third = st["soa"]["events"][1]["observed_at"]
    st["soa"]["events"] = st["soa"]["events"][:1]
    st["soa"]["barrier"] = {"clean_after": kept, "reason": "as before the third change"}
    mp.save(st)
    soa.t = kept - BASE + 5.0                                        # the first gap's wait is over; the third change's own (900 s before it) is not
    assert BASE + soa.t < third + 900 + 60
    found_again = BASE + soa.t
    with pytest.raises(mp.Refused, match="960 s of the washout are left \\(a conservative wait: the changes \\[3\\] have no propagation event"):
        soa.trial("wake")
    e = entry(world)
    assert [g["changes_without_an_event"] for g in e["gaps"]] == [[1], [3]] and e["gaps"][0] == gap and e["gaps"][1]["clean_after"] >= found_again + 960.0
    assert "address" not in world.state()["sets"], "no change was sent while a wait was outstanding"
    # a gap whose current SOA cannot be confirmed starts nothing
    st = mp.load()
    st["soa"]["gaps"], st["soa"]["events"] = [], []
    mp.save(st)
    world.servers_say = {"ns-2.awsdns-02.co.uk": {"unknown": "timeout"}}
    with pytest.raises(mp.Refused, match="the SOA's history has a gap and the SOA it expects now cannot be confirmed at every name server"):
        soa.trial("wake")
    assert entry(world)["gaps"] == []


@pytest.mark.parametrize("barrier", [None, {}, {"clean_after": "soon"}, {"clean_after": 0.0}])
def test_with_a_confirmed_history_a_barrier_that_is_missing_or_too_early_never_means_no_wait(soa, world, barrier):
    """The number kept in the state is not the only fact; the events are."""
    soa.soa("soa-low")
    st = mp.load()
    st["soa"]["barrier"] = barrier
    mp.save(st)
    said = ("9[0-9][0-9] s of the washout are left" if barrier == {"clean_after": 0.0}
            else "the SOA's washout time in the state does not read although the SOA was changed")
    for _ in range(2):
        with pytest.raises(mp.Refused, match=said):
            soa.trial("wake")
    assert "address" not in world.state()["sets"] and entry(world)["barrier"] == barrier, "nothing was sent and nothing was repaired silently"
    soa.trial("steady")                                              # which needs no clean caches


def test_an_soa_that_changes_while_a_trial_runs_makes_it_no_result_and_keeps_what_happened(soa, world):
    """The check after the trial read the SOA and did not compare it."""
    original = dict(zone_soa(world))
    soa.rule = lambda url, n: runs.low_soa(world) if n == 30 else None      # somebody else lowers the SOA during the probes
    with pytest.raises(mp.Refused, match="VOID: the trial steady-1-.*after the trial: the run's zone's SOA is not the one its history expects"):
        soa.trial("steady")
    assert entry(world)["original"] == original and soa_part.expected(entry(world)) == original, "the reading replaces nothing"
    assert world.state()["trials"][0]["ended"] == "void" and len(soa.probes) == 60


def test_an_soa_trial_whose_soa_is_changed_back_before_its_end_is_no_result_and_its_change_stays_confirmed(soa, world):
    original = dict(zone_soa(world))
    real, seen = world.before, {"listings": 0}

    def before(cmd, args):
        real(cmd, args)
        if world.batches and cmd == "route53 list-resource-record-sets" and "--start-record-name" in args:
            seen["listings"] += 1                                    # the check after the trial reads the name: by then somebody
            sets = world.zones[world.child()]["sets"]                # else has put the original SOA back
            sets[sets.index(zone_soa(world))] = original
    world.before = before
    with pytest.raises(mp.Refused, match="VOID: the trial soa-low-1-.*after the trial: the run's zone's SOA is not the one its history expects"):
        soa.soa("soa-low")
    e = entry(world)
    assert seen["listings"] >= 1 and e["ops"][0]["confirmed_by"] == "INSYNC" and len(e["events"]) == 1 and e["barrier"], "what happened stays"
    assert soa_part.expected(e) == e["low"] and e["original"] == original and world.state()["trials"][0]["ended"] == "void"


def test_an_soa_trial_settles_an_earlier_address_change_by_reading_as_a_probing_trial_does(soa, world):
    """A sleep whose delete was PENDING when it ended, then INSYNC."""
    runs.present(world, soa)
    world.insync = False
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*the change is not confirmed"):
        soa.trial("sleep")
    with pytest.raises(mp.Refused, match="a change of this run is still pending"):
        soa.soa("soa-low")                                           # still PENDING: nothing is admitted and nothing sent
    assert world.batches == []
    world.insync = True
    soa.soa("soa-low")
    state = world.state()
    assert state["sets"]["address"]["deletes"][0]["confirmed_by"] == "INSYNC" and entry(world)["ops"][0]["confirmed"] is True
    assert [t["ended"] for t in state["trials"]] == ["incomplete", "valid"], "the sleep stays as it ended"


def test_an_soa_that_differs_without_a_change_that_explains_it_authorises_nothing(soa, world):
    soa.trial("steady")                                              # the first trial of any kind writes the original down
    assert entry(world)["original"] == zone_soa(world) and entry(world)["ops"] == []
    runs.low_soa(world)                                              # somebody else changes the SOA
    for kind in ("steady", "wake"):
        with pytest.raises(mp.Refused, match="the run's zone's SOA is not the one its history expects, and no change of this run explains it; no trial starts"):
            soa.trial(kind)
    for kind in ("soa-low", "soa-back"):
        with pytest.raises(mp.Refused, match="not the one its history expects, and no change of this run explains it; nothing is sent"):
            soa.soa(kind)
    assert world.batches == [] and len(world.state()["trials"]) == 1


@pytest.mark.parametrize("end", ["unknown", "pending", "refused", "never_sent", "attested", "confirmed"])
def test_the_removal_asks_at_the_zones_boundary_on_every_run_and_never_restores(soa, world, end, monkeypatch):
    real_write = part.Record.write
    if end in ("unknown", "attested"):
        world.soa_mode = "lost"
    elif end == "pending":
        world.insync = False
    elif end == "refused":
        world.soa_mode = "refused"
    elif end == "never_sent":
        def no_journal_line(self, line, /, **fields):
            if line == "change" and fields.get("phase") == "journalled":
                raise part.EvidenceLost("a change line of the record could not be written (OSError)")
            return real_write(self, line, **fields)
        monkeypatch.setattr(part.Record, "write", no_journal_line)
    if end == "confirmed":
        soa.soa("soa-low")
    else:
        with pytest.raises(mp.Refused, match="INCOMPLETE"):
            soa.soa("soa-low")
    monkeypatch.setattr(part.Record, "write", real_write)
    world.soa_mode = "ok"
    if end == "attested":
        mp.resolve_create("soa", reason="the request never left this machine", evidence="scratch/debug.log", who="igor", wall=lambda: BASE + soa.t)
    (op,) = entry(world)["ops"]
    assert bool(op.get({"unknown": "x", "pending": "x"}.get(end, end))) is (end not in ("unknown", "pending")), "the change ended as this case says"
    batches, held = len(world.batches), zone_soa(world)
    if end in ("unknown", "pending"):
        word = "UNRESOLVED" if end == "unknown" else "PENDING"
        for _ in range(2):                                           # the second run finds the pilot's removal already written down
            with pytest.raises(mp.Refused, match=f"{word}: a change of the run's zone's SOA .* is not settled; the zone is kept"):
                soa.remove()
            state = world.state()
            assert world.child() is not None and "removed" not in state and state["pilot_removed"] is True and world.by("route53 delete-hosted-zone") == []
        if end == "unknown":
            mp.resolve_create("soa", reason="the request never left this machine", evidence="scratch/debug.log", who="igor", wall=lambda: BASE + soa.t)
        else:
            world.insync = True
    soa.remove()
    assert world.state()["removed"] and world.child() is None
    assert len(world.batches) == batches, "the removal sends no SOA change: the original is not restored"
    assert (held["TTL"] == 60) is (end in ("pending", "confirmed")), "the zone went with the SOA it had"


def test_the_budget_and_a_lost_line_at_the_launch_and_a_lost_line_after_the_send(soa, world, monkeypatch):
    monkeypatch.setattr(soa_part, "AFTER", 150.0)
    state = mp.load()
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE + soa.t - 7200 + 100))
    mp.save(state)
    with pytest.raises(mp.Refused, match="an SOA trial may need 150 s and 100 s of the run's two hours are left; it is not started"):
        soa.soa("soa-low")
    assert "trials" not in world.state() and world.batches == []
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE + soa.t - 7200 + 200))
    mp.save(state)
    real_reserve = part.reserve_trial

    def stalled(state_, kind, wall):
        got = real_reserve(state_, kind, wall)
        soa.pause(100.0)                                             # a stall between admission and the launch
        return got
    monkeypatch.setattr(part, "reserve_trial", stalled)
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*the run's two hours ended before the change could be sent"):
        soa.soa("soa-low")
    monkeypatch.setattr(part, "reserve_trial", real_reserve)
    e = entry(world)
    assert e["ops"][0]["never_sent"]["why"].startswith("the run's two hours could no longer hold") and world.batches == [] and soa_part.open_soa(e) is None
    state = mp.load()
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE + soa.t - 600))
    mp.save(state)
    real_write = part.Record.write

    def no_journal_line(self, line, /, **fields):
        if line == "change" and fields.get("phase") == "journalled":
            raise part.EvidenceLost("a change line of the record could not be written (OSError)")
        return real_write(self, line, **fields)
    monkeypatch.setattr(part.Record, "write", no_journal_line)
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*a change line of the record could not be written"):
        soa.soa("soa-low")
    assert "could not be written" in entry(world)["ops"][1]["never_sent"]["why"] and world.batches == []

    def no_answer_line(self, line, /, **fields):
        if line == "change" and fields.get("phase") == "answer":
            raise part.EvidenceLost("a change line of the record could not be written (OSError)")
        return real_write(self, line, **fields)
    monkeypatch.setattr(part.Record, "write", no_answer_line)
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*a change line of the record could not be written"):
        soa.soa("soa-low")
    op = entry(world)["ops"][2]
    assert len(world.batches) == 1 and op["accepted"] is True and op["change"] and op["confirmed_by"] == "INSYNC" and len(entry(world)["events"]) == 1, \
        "a line lost after the send loses nothing of the operation"
    assert world.state()["trials"][-1]["ended"] == "incomplete"


def test_status_names_the_soas_changes_a_refusal_and_the_washout(soa, world, capsys):
    soa.soa("soa-low")
    world.soa_mode = "lost"
    with pytest.raises(mp.Refused, match="INCOMPLETE"):
        soa.soa("soa-back")
    world.soa_mode = "ok"
    lines = soa_part.status_lines(world.state(), lambda: BASE + soa.t)
    assert lines[0] == "the SOA the run's history expects: record TTL 60 s, negative time 60 s (the original: 900 s)"
    assert "SOA change 1 (low, REQ-594 measure-parked" in lines[1] and lines[1].endswith("confirmed by INSYNC")
    assert "SOA change 2 (back," in lines[2] and "OPEN: no acknowledgement came; it does not read as applied. No trial starts and the zone is kept" in lines[2]
    assert lines[3].startswith("the washout for wake and cache: 9") and "s left (the change 1 (low) was observed propagated; the negative time before it was 900 s)" in lines[3]
    capsys.readouterr()
    mp.status(lambda *x: world.ask(*x), lambda *x: world.look(*x))
    assert "SOA change 2 (back," in capsys.readouterr().out, "the whole --status prints them"


def test_status_writes_nothing_also_with_a_gap_nobody_covered_and_cannot_undo_another_commands_work(soa, world, capsys):
    """--status runs without the lock; a repair in it saved an old snapshot over a newer state."""
    soa.soa("soa-low")
    soa.soa("soa-back")
    st = mp.load()
    st["soa"]["events"] = st["soa"]["events"][1:]                     # the earlier event is missing; no command has covered the gap
    mp.save(st)
    before = world.path.read_bytes()
    real_save, saves = mp.save, []
    mp.save = lambda state: saves.append(1) or real_save(state)
    try:
        capsys.readouterr()
        mp.status(lambda *x: world.ask(*x), lambda *x: world.look(*x))
        said = capsys.readouterr().out
        lines = soa_part.status_lines(mp.load(), lambda: BASE + soa.t)
    finally:
        mp.save = real_save
    assert saves == [] and world.path.read_bytes() == before, "the whole --status leaves the state file as it was"
    assert "the SOA's history has a gap that no command has covered yet (changes [1] without an event)" in said
    assert any(line.startswith("the washout for wake and cache") for line in lines) and mp.load()["soa"]["gaps"] == []
    # the interleaving: status has loaded its snapshot; another command, under the lock, journals and sends a change; status goes on
    snapshot = mp.load()
    other = mp.load()
    op = pilot.send_address(other, "CREATE", "t-other", lambda: BASE + soa.t)
    assert op["change"] in world.state()["pending"]
    soa_part.status_lines(snapshot, lambda: BASE + soa.t)            # with the old snapshot in hand
    after = world.state()
    assert after["sets"]["address"]["creates"][0]["marker"] == op["marker"] and op["change"] in after["pending"], "the other command's entry is still there"
    assert after["soa"]["gaps"] == [], "and the gap is left for a command that holds the lock"


def test_an_soa_trial_needs_only_the_runs_dns(world, monkeypatch):
    world.dns()                                                      # no pilot: no bucket, no distribution
    state = mp.load()
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE - 600))
    mp.save(state)
    s = runs.Sim.__new__(runs.Sim)
    s.cloud, s.t = world, 0.0
    s.pause = lambda seconds: setattr(s, "t", s.t + seconds)
    made = []

    def aws(*args):
        a = [x for x in args if x not in ("--output", "json")]
        if a[:2] == ["route53", "change-resource-record-sets"] and len(json.loads(a[a.index("--change-batch") + 1])["Changes"]) == 2:
            batch = json.loads(a[a.index("--change-batch") + 1])
            sets = world.zones[world.child()]["sets"]
            sets[sets.index(batch["Changes"][0]["ResourceRecordSet"])] = batch["Changes"][1]["ResourceRecordSet"]
            made.append(batch)
            world.comments["/change/C000000000099"] = batch["Comment"]
            return 0, json.dumps({"ChangeInfo": {"Id": "/change/C000000000099", "Status": "PENDING"}}), ""
        assert a[0] not in ("cloudfront", "s3api"), "an SOA trial reads neither the distribution nor the origin"
        return world.aws(*args)
    monkeypatch.setattr(mp.aws_, "aws", aws)
    monkeypatch.setattr(mp, "aws_once", aws)

    def observe(server, name, kind):
        got = world.ask(server, name, kind)
        return {"unknown": "x"} if got is None else {"rcode": "NOERROR", "authoritative": True, "truncated": False, "soa": None,
                                                     "answers": [{"ttl": 60, "value": v} for v in got]}

    def no_probe(*a, **kw):
        raise AssertionError("an SOA trial sends no probe")
    tools = part.Tools(probe=no_probe, observe=observe, clock=lambda: s.t, wall=lambda: BASE + s.t, pause=s.pause)
    soa_part.trial("soa-low", tools)
    assert len(made) == 1 and world.state()["trials"][0]["ended"] == "valid" and "distribution" not in world.state()
    world.zones[world.child()]["sets"].append(dns_suite.rr(world.state()["routing"]["name"], "A", ["203.0.113.7"]))
    with pytest.raises(mp.Refused, match="the measurement name does not hold exactly its routing record"):
        soa_part.trial("soa-back", tools)
    assert len(made) == 1


def test_main_routes_the_soa_kinds_and_the_resolver(soa, world, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(soa_part, "trial", lambda kind: called.append(kind))
    assert mp.main(["--trial", "soa-low"]) == 0 and mp.main(["--trial", "soa-back"]) == 0 and called == ["soa-low", "soa-back"]
    assert mp.main(["--trial", "soa-low", "--unprimed"]) == 1 and "--unprimed belongs to wake" in capsys.readouterr().err
    assert mp.main(["--resolve", "soa", "/change/C1"]) == 1 and "no create of the soa record is unresolved" in capsys.readouterr().err
    assert mp.main(["--resolve", "soa"]) == 2 and "|soa (<change id>" in capsys.readouterr().err
