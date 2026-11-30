"""REQ-594 clause 6 (the parked measurement plan, sections 13 and 14): a trial of the
parked measurement, make measure-parked ARGS='--trial <kind>'.

The account is the pilot suite's (Route 53, S3 and CloudFront answering as the services do). Time, the probes, the name
servers and the outstanding calls are a simulation with one clock: a probe costs simulated time, the answer of the
change request arrives after a delay while the change itself applies at once, and CloudFront follows the address a
while after Route 53 has it. Nothing here sleeps or reaches the network.
"""
import importlib.util
import json
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("pilot_suite", ROOT / "backend" / "tests" / "test_req594_measure_parked_pilot.py")
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)
world = suite.world                         # the pilot suite's fixture: the account and a run's state in a temporary folder
mp, pilot, dns_suite = suite.mp, suite.pilot, suite.dns_suite
part = mp.trials_part()
BASE = 1_800_000_000.0


class Later:
    """A call that was started and whose result comes after `delay` simulated seconds."""
    def __init__(self, sim, call, delay):
        self.sim, self.ready = sim, sim.t + delay
        try:
            self.value = call()
        except Exception as exc:    # noqa: BLE001
            self.value = exc

    def done(self):
        return self.sim.t >= self.ready

    def wait(self, seconds):
        self.sim.t = max(self.sim.t, min(self.ready, self.sim.t + seconds))
        return self.done()

    def result(self):
        return self.value


class Sim:
    def __init__(self, cloud):
        self.cloud, self.t, self.cost = cloud, 0.0, 0.05
        self.answer_delay, self.look_delay, self.lag = 2.0, 0.0, 20.0     # the change's answer; a look; CloudFront behind Route 53
        self.changes, self.probes, self.spawned, self.noted, self.rule = [], [], [], [], None
        self.sent_at, self.started_last_look_at, self.not_launched, self.startup = 0.0, 0.0, 0, 0.0
        real = cloud.before

        def before(cmd, args):
            real(cmd, args)
            if cmd == "route53 change-resource-record-sets" and '"A"' in args[args.index("--change-batch") + 1] and cloud.change != "lost":
                self.changes.append((self.t, json.loads(args[args.index("--change-batch") + 1])["Changes"][0]["Action"]))
        cloud.before = before
        self.tools = part.Tools(probe=self.probe, observe=self.observe, spawn=self.spawn, clock=lambda: self.t,
                                wall=lambda: BASE + self.t, pause=self.pause)

    def pause(self, seconds):
        self.t += seconds

    def spawn(self, call):
        first = not self.spawned or self.spawned[-1] == "trial-over"
        self.spawned.append("sender" if first else "look")
        self.started_last_look_at = self.started_last_look_at if first else self.t - self.sent_at
        self.sent_at = self.t if first else self.sent_at
        return Later(self, call, self.answer_delay if first else self.look_delay)

    def through_cloudfront(self):
        """What CloudFront gives now: the origin's answer once it has followed a created address, its own error otherwise."""
        effective = [action for at, action in self.changes if at + self.lag <= self.t]
        return "origin" if effective and effective[-1] == "CREATE" else "error"

    def probe(self, url, max_time=8.0, connect=4.0, process=12.0, host=None, ends=None, cutoff=None, keep=()):
        start, bucket = self.t, self.cloud.state()["bucket"]["name"]
        limits = part.launch_limits(ends, lambda: self.t, max_time, process, cutoff)       # as the real probe does at its launch
        if isinstance(limits, str):
            self.not_launched += limits == "its promised end was too near"
            return {"url": url, "host": host, "ended": "not-launched", "exit": None, "error": limits, "timings": None, "remote_ip": None,
                    "http_version": None, "status": None, "headers": {}, "head": None, "body": None, "code": None, "bucket": None,
                    "mono_start": start, "mono_end": start, "wall_start": BASE + start, "wall_end": BASE + start}
        max_time = limits[0]
        if not host and self.startup and self.changes:
            self.t += self.startup                                   # the child's creation took this long, after its limits were computed
            start = self.t
        if host:
            token = "origin" if host in self.cloud.buckets else "unexpected"
        else:
            self.noted.append(mp.load()["probing"]["last_start"] == BASE + start)
            self.probes.append({"url": url, "start": start, "max_time": max_time, "lease": mp.load()["probing"]["active_until"] - BASE, "keep": keep})
            token = (self.rule and self.rule(url, len(self.probes))) or self.through_cloudfront()
        if token == "interrupt":
            raise KeyboardInterrupt()
        self.t += max_time if token == "timeout" else self.cost
        seen = {"url": url, "host": host, "ended": "exit", "exit": 28 if token == "timeout" else 0, "error": None,
                "timings": None if token == "timeout" else {"time_starttransfer": self.cost / 2, "time_total": self.cost},
                "remote_ip": "18.66.1.1", "http_version": "2", "status": None, "headers": {}, "head": None, "body": None, "code": None,
                "bucket": None, "mono_start": start, "mono_end": self.t, "wall_start": BASE + start, "wall_end": BASE + self.t}
        if token == "origin":
            seen.update(status=404, headers={"server": "AmazonS3", "x-amz-cf-pop": "ZRH55-P1"}, code="NoSuchWebsiteConfiguration", bucket=bucket)
        elif token == "error":
            seen.update(status=503, headers={"server": "CloudFront", "x-amz-cf-pop": "ZRH55-P1"})
        elif token == "unexpected":
            seen.update(status=200, headers={"server": "CloudFront"})
        return seen

    def observe(self, server, name, kind):
        got = self.cloud.ask(server, name, kind)
        return {"unknown": "no answer"} if got is None else {"rcode": "NOERROR", "authoritative": True, "truncated": False,
                                                              "answers": [{"ttl": 60, "value": v} for v in got], "soa": None}

    def trial(self, kind, unprimed=False):
        self.spawned.append("trial-over")
        return part.trial(kind, unprimed, self.tools)


@pytest.fixture
def sim(world):
    world.dns()
    world.pilot()
    state = mp.load()
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE - 600))    # ten minutes of the two hours are gone
    mp.save(state)
    return Sim(world)


def record(world):
    state = world.state()
    lines = []
    for n in range(1, state["stream"]["segment"] + 1):
        path = world.path.with_name(f"measure-parked-{state['run']}.{n}.jsonl")
        lines += [json.loads(x) for x in path.read_text().splitlines() if x.endswith("}")]
    return lines


def low_soa(world):
    """The run's zone with a negative time of 60 s, as after the soa-low trial."""
    zone = world.zones[world.child()]
    soa = next(s for s in zone["sets"] if s["Type"] == "SOA")
    soa["TTL"], soa["ResourceRecords"] = 60, [{"Value": soa["ResourceRecords"][0]["Value"].rsplit(" ", 1)[0] + " 60"}]


def present(world, sim):
    """The address created and confirmed, as after a valid wake."""
    state = mp.load()
    op = pilot.send_address(state, "CREATE", "setup", lambda: BASE)
    assert pilot.settle_address(state, op, "CREATE", sim.pause, lambda: sim.t, lambda *a: world.ask(*a)) is True
    sim.changes[-1] = (-1000.0, "CREATE")           # long ago: CloudFront has followed it


def test_steady_is_sixty_fresh_probes_one_a_second_each_noted_in_the_state_before_it_goes(sim, world):
    sim.trial("steady")
    state, lines = world.state(), record(world)
    (entry,) = state["trials"]
    assert entry["ended"] == "valid" and entry["started"] is True and entry["id"].startswith("steady-1-")
    assert [x["line"] for x in lines] == ["trial-start"] + ["probe"] * 60 + ["trial-end"]
    domain = state["distribution"]["domain"]
    assert [p["url"] for p in sim.probes] == [f"https://{domain}/t/{entry['id']}/{n}" for n in range(1, 61)], "https, and a path never asked before"
    assert all(sim.noted) and len(sim.noted) == 60
    starts = [p["start"] for p in sim.probes]
    assert min(b - a for a, b in zip(starts, starts[1:])) >= 0.999, "at most one a second"
    end = lines[-1]
    assert end["outcome"] == "valid" and end["observed"]["counts"] == {"fresh error-observed": 60} and end["observed"]["complete"] is True
    assert lines[0]["before"]["address"] == "absent" and lines[0]["before"]["negative_time"] == 900 and lines[0]["intends"] is None
    assert dns_suite_changes(world, state) == [] and "address" not in state["sets"], "steady changes nothing"
    assert state["probing"]["last_start"] < state["probing"]["ended"] <= BASE + sim.t, "the command wrote the end of its own probing"


def test_wake_probes_while_the_answer_is_outstanding_and_reports_what_it_observed(sim, world):
    sim.answer_delay = 6.0
    at_send = {}
    real = world.before

    def before(cmd, args):
        real(cmd, args)
        if cmd == "route53 change-resource-record-sets" and '"A"' in args[args.index("--change-batch") + 1]:
            at_send.update(lines=[x["line"] + ":" + str(x.get("phase")) for x in record(world)], state=world.state())
    world.before = before
    sim.trial("wake")
    state, lines = world.state(), record(world)
    (entry,) = state["trials"]
    assert at_send["lines"][0] == "trial-start:None" and at_send["lines"][-1] == "change:journalled", "the start line and the journal before the request"
    assert at_send["state"]["sets"]["address"]["creates"][0]["change"] is None and at_send["state"]["trials"][0]["started"] is True
    probes = [x for x in lines if x["line"] == "probe"]
    assert [x["role"] for x in probes[:5]] == ["prime"] * 5 and probes[5]["role"] == "fresh" and probes[4]["start"] is None
    end = lines[-1]["observed"]
    assert end["answer_at"] >= 6.0 and len([x for x in probes if x["role"] == "fresh" and x["end"] < end["answer_at"]]) >= 5, "probes went on meanwhile"
    assert probes[5]["start"] < 0.5, "the first probe goes at once, not after the answer"
    first = end["first_observed_origin_shaped"]
    assert 20.0 <= first["start"] < 21.5 and first["first_byte"] > first["start"] and first["end"] > first["first_byte"]
    assert end["last_observed_error_within_this_window"]["start"] < first["start"]
    assert (end["recovery"], end["stabilisation"], end["ended_by"], end["window"]) == ("observed", "established", "stopped", 960.0)
    assert end["priming"]["baseline"] == "the expected error was observed" and end["priming"]["classes"] == ["error-observed"] * 5
    assert 140.0 <= probes[-1]["end"] < 145.0, "it ended once 120 s of origin-shaped answers had been observed"
    assert entry["ended"] == "valid" and lines[-1]["outcome"] == "valid" and lines[-1]["observed"]["after"]["address"] == "present"
    op = state["sets"]["address"]["creates"][0]
    assert op["confirmed"] is True and op["confirmed_by"] == "INSYNC" and op["trial"] == entry["id"] and state["pending"] == {}
    looks = [x for x in lines if x["line"] == "dns"]
    assert looks and looks[0]["change"] is None and looks[-1]["status"] == "INSYNC" and end["insync_first_observed_at"] >= 6.0
    assert end["name_servers_first_observed_at"] is not None and "does not show" not in end["note"] and "sequence of observations" in end["note"]
    assert len(dns_suite_changes(world, state)) == 1


def dns_suite_changes(world, state):
    return [c for c in world.changes(state["zone"]["id"]) if '"A"' in c[c.index("--change-batch") + 1]]


def test_a_slow_look_holds_no_probe_up_and_only_one_look_runs_at_a_time(sim, world):
    sim.look_delay = 50.0
    sim.trial("wake")
    lines = record(world)
    fresh = [x for x in lines if x["line"] == "probe" and x["role"] == "fresh"]
    assert max(b["start"] - a["start"] for a, b in zip(fresh, fresh[1:])) < 1.2
    looks = [x for x in lines if x["line"] == "dns"]
    assert 2 <= len(looks) <= 4 and all(b["at"] - a["at"] >= 50.0 for a, b in zip(looks, looks[1:]))


def test_a_change_whose_answer_never_comes_is_settled_by_the_name_servers_and_the_trial_stands(sim, world):
    world.change = "lost-made"
    sim.answer_delay = 120.0
    sim.trial("wake")
    world.change = "ok"
    state, lines = world.state(), record(world)
    op = state["sets"]["address"]["creates"][0]
    assert op["change"] is None and op["confirmed_by"] == "every name server of the run's zone" and state["trials"][0]["ended"] == "valid"
    answer = next(x for x in lines if x["line"] == "change" and x["phase"] == "answer")
    assert answer["change"] is None and answer["said"] == "TimeoutExpired" and answer["at"] >= 120.0
    assert lines[-1]["observed"]["recovery"] == "observed"
    # a request that has still not ended when the command must: the trial does not come back as valid over work that may go on
    low_soa(world)
    sim.changes[-1] = (-1e9, "CREATE")
    sim.trial("sleep")
    sim.answer_delay = 5000.0
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-3-.* is not a result \\(the change's request had not ended"):
        sim.trial("wake")
    assert world.state()["sets"]["address"]["creates"][1]["confirmed_by"] == "every name server of the run's zone", "what holds is still written down"


def test_a_change_that_is_not_confirmed_makes_the_trial_incomplete_and_rejects_nothing(sim, world):
    low_soa(world)
    world.change = "lost"                                            # the request's outcome is unknown and nothing applies
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-1-.* is not a result \\(the change is not confirmed; it stays the address's open change"):
        sim.trial("wake")
    world.change = "ok"
    state, end = world.state(), record(world)[-1]
    assert state["trials"][0]["ended"] == "incomplete" and end["outcome"] == "incomplete" and end["observed"]["recovery"].startswith("no origin-shaped answer within 120 s")
    assert mp.open_op(state["sets"]["address"]) is not None, "the change stays open for --resolve or a later reading"
    with pytest.raises(mp.Refused, match="a change of the address is unresolved"):
        sim.trial("steady")
    assert len(world.state()["trials"]) == 1, "nothing was reserved for a trial that may not start"


def test_a_client_failure_or_a_gap_starts_the_stabilisation_again(sim, world):
    sim.rule = lambda url, n: "timeout" if n == 100 else None        # one timeout well after recovery
    sim.trial("wake")
    probes = [x for x in record(world) if x["line"] == "probe"]
    failed = next(x for x in probes if x["class"] == "client")
    assert failed["reason"] == "timeout" and probes[-1]["end"] - failed["end"] >= 120.0 and record(world)[-1]["observed"]["stabilisation"] == "established"
    stable = part.Stable()
    row = lambda start, kind="origin-shaped", role="fresh": {"role": role, "class": kind, "start": start, "end": start + 0.1}   # noqa: E731
    for t in range(0, 100):
        assert stable.take(row(float(t))) is False
    assert stable.take(row(104.0)) is False and stable.since == 104.0, "a gap in observing is no observation"
    assert stable.take(row(105.0, role="fixed")) is False and stable.since == 104.0, "a fixed path shows nothing about reaching the origin"
    assert stable.take(row(106.0, "error-observed")) is False and stable.since is None
    for t in range(107, 227):
        assert stable.take(row(float(t))) is False
    assert stable.take(row(227.0)) is True
    later = part.Stable()
    assert later.take(row(300.0)) is False
    for t in range(301, 440):                                        # only the fixed path from here on: no observation of the origin being reached
        assert later.take(row(float(t), role="fixed")) is False


def test_with_the_low_soa_the_window_is_120_s_and_stabilisation_is_reported_as_not_established(sim, world):
    low_soa(world)
    sim.trial("wake")
    end = record(world)[-1]
    assert end["outcome"] == "valid" and end["observed"]["window"] == 120.0 and end["observed"]["ended_by"] == "window"
    assert end["observed"]["recovery"] == "observed" and end["observed"]["stabilisation"].startswith("not established")
    assert [x for x in record(world) if x["line"] == "probe"][-1]["end"] <= 120.0, "the window is not stretched"


def test_a_complete_window_without_recovery_is_a_valid_result_that_says_so(sim, world):
    low_soa(world)
    sim.lag = 100000.0                                               # CloudFront does not follow within the window
    sim.trial("wake")
    end = record(world)[-1]
    assert end["outcome"] == "valid" and end["observed"]["recovery"] == "no origin-shaped answer within 120 s (right-censored)"
    assert end["observed"]["error_in_the_last_120_s"] is True and end["observed"]["first_observed_origin_shaped"] is None


def test_an_unexpected_answer_voids_the_trial_and_changes_no_operational_fact(sim, world):
    sim.rule = lambda url, n: "unexpected" if n == 12 else None
    with pytest.raises(mp.Refused, match="VOID: the trial wake-1-.* is not a result \\(an unexpected answer on /t/wake-1-.*: 200 from CloudFront"):
        sim.trial("wake")
    state, lines = world.state(), record(world)
    assert len([x for x in lines if x["line"] == "probe"]) == 12 and lines[-1]["outcome"] == "void" and state["trials"][0]["ended"] == "void"
    op = state["sets"]["address"]["creates"][0]
    assert op["confirmed"] is True and op["change"], "the change was sent and is confirmed: a void trial rolls nothing back"
    assert pilot.address_state(state) == "present"


def test_no_start_line_no_change_and_a_lost_line_later_stops_new_work_but_keeps_what_was_sent(sim, world, monkeypatch):
    real = part.Record.write

    def no_start(self, line, /, **fields):
        if line == "trial-start":
            raise part.EvidenceLost("a trial-start line of the record could not be written (OSError)")
        return real(self, line, **fields)
    monkeypatch.setattr(part.Record, "write", no_start)
    with pytest.raises(mp.Refused, match="a trial-start line .* the trial wake-1-.* did not begin and nothing was sent"):
        sim.trial("wake")
    state = world.state()
    assert state["trials"][0]["started"] is False and "address" not in state["sets"] and sim.probes == [] and part.unfinished(state) == []

    def lost_later(self, line, /, **fields):
        if line == "probe" and fields["n"] == 9:
            raise part.EvidenceLost("a probe line of the record could not be written (OSError)")
        return real(self, line, **fields)
    monkeypatch.setattr(part.Record, "write", lost_later)
    sim.answer_delay = 60.0                                          # the request's answer is still outstanding when the line is lost
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-2-.* is not a result \\(a probe line of the record could not be written"):
        sim.trial("wake")
    state = world.state()
    assert len(sim.probes) == 9 and state["trials"][1]["ended"] == "incomplete" and state["trials"][1]["id"].startswith("wake-2-")
    op = state["sets"]["address"]["creates"][0]
    assert op["change"] and op["confirmed_by"] == "INSYNC", "the request's answer was still taken into its operation"
    assert not any(x["line"] == "trial-end" for x in record(world)), "nothing is written to a record that lost a line"


def test_a_line_lost_while_the_answer_is_collected_at_the_end_still_makes_the_trial_incomplete(sim, world, monkeypatch):
    real = part.Record.write

    def lost_at_the_end(self, line, /, **fields):
        if line == "change" and fields.get("phase") == "answer":
            raise part.EvidenceLost("a change line of the record could not be written (OSError)")
        return real(self, line, **fields)
    monkeypatch.setattr(part.Record, "write", lost_at_the_end)
    sim.answer_delay = 200.0                                         # the answer comes after the observations are complete, while it is waited for
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-1-.* is not a result \\(a change line of the record could not be written"):
        sim.trial("wake")
    state = world.state()
    assert state["trials"][0]["ended"] == "incomplete" and state["sets"]["address"]["creates"][0]["confirmed_by"] == "INSYNC"


def test_unprimed_sends_no_probe_before_the_change_and_needs_the_quiet_interval(sim, world):
    low_soa(world)
    sim.trial("steady")
    with pytest.raises(mp.Refused, match="--unprimed needs 120 s without a probe of this run; [0-9]+ s have passed"):
        sim.trial("wake", unprimed=True)
    assert len(world.state()["trials"]) == 1 and "address" not in world.state()["sets"]
    sim.pause(130.0)
    before = len(sim.probes)
    sim.trial("wake", unprimed=True)
    lines = record(world)
    mine = [x for x in lines if x["line"] == "probe" and x["trial"].startswith("wake-")]
    assert all(x["role"] == "fresh" and x["start"] is not None for x in mine) and len(sim.probes) - before == len(mine)
    end = lines[-1]["observed"]
    assert end["priming"]["baseline"] == "not asked for" and "not an empty cache" in end["priming"]["asked"]
    start = next(x for x in lines if x["line"] == "trial-start" and x["kind"] == "wake")
    assert start["unprimed"] is True and start["quiet_for"] >= 120.0
    with pytest.raises(mp.Refused, match="a trial is one of steady, wake, sleep, cache; --unprimed belongs to wake"):
        sim.trial("sleep", unprimed=True)


def test_sleep_deletes_the_address_and_observes_a_fixed_window(sim, world):
    present(world, sim)
    sim.trial("sleep")
    state, lines = world.state(), record(world)
    end = lines[-1]["observed"]
    assert lines[-1]["outcome"] == "valid" and end["window"] == 300.0 and 19.0 <= end["last_observed_origin_shaped"]["start"] < 20.5
    assert end["tail"] == "an error was the last answer within the window" and 298.0 < lines[-2]["end"] <= 300.0
    gone = state["sets"]["address"]["deletes"][0]
    assert gone["confirmed"] is True and gone["of"] == state["sets"]["address"]["creates"][0]["marker"] and pilot.address_state(state) == "absent"
    present(world, sim)
    sim.changes[-1], sim.lag = (-1e9, "CREATE"), 100000.0           # CloudFront does not follow the delete within the window
    sim.trial("sleep")
    assert record(world)[-1]["observed"]["tail"] == "the origin's answer was still observed at the window's end (censored)"
    present(world, sim)
    sim.changes[-1], began = (-1e9, "CREATE"), sim.t
    sim.rule = lambda url, n: "timeout" if sim.t > began + 290 else None
    sim.trial("sleep")
    assert record(world)[-1]["observed"]["tail"].startswith("the last answer was a client failure: whether the origin's tail had ended is not known")


def test_cache_is_one_request_a_second_in_all_fixed_and_fresh_in_turn(sim, world):
    low_soa(world)
    def rule(url, n):
        if "/fixed/" in url and sim.changes:                         # the error stays on the fixed path a while longer
            return "error" if sim.t < sim.changes[-1][0] + sim.lag + 12.0 else None
        return None
    sim.rule = rule
    sim.trial("cache")
    lines = record(world)
    probes = [x for x in lines if x["line"] == "probe"]
    assert probes[0]["role"] == "fixed-prime" and probes[0]["class"] == "error-observed" and probes[1]["role"] == "fixed"
    turns = [x["role"] for x in probes[1:]]
    assert turns == (["fixed", "fresh"] * len(turns))[:len(turns)], "in turn"
    assert min(b["start"] - a["start"] for a, b in zip(probes[1:], probes[2:])) >= 0.999, "one request a second in all, not one of each"
    end = lines[-1]["observed"]
    fresh, fixed = end["fresh_control_first_origin_shaped"], end["fixed_path_origin_shaped_after_it"]
    assert 20.0 <= fresh["start"] < 22.5 and fixed["start"] >= 32.0 and fixed["path"].startswith("/fixed/cache-1-") and end["ended_by"] == "stopped"
    assert end["comparison"] == "observed on one edge location and address" and "not a measured caching time" in end["this_is"]
    assert lines[-1]["outcome"] == "valid" and pilot.address_state(world.state()) == "present", "the address stays; nothing is rolled back"


def test_cache_counts_the_fixed_path_only_after_a_fresh_control_reached_the_origin(sim, world):
    low_soa(world)

    def rule(url, n):
        if not sim.changes:
            return None
        since = sim.t - sim.changes[-1][0]
        return ("origin" if since > 5.0 else "error") if "/fixed/" in url else ("origin" if since > 30.0 else "error")
    sim.rule = rule                                                  # the fixed path gives the origin's answer long before a fresh one does
    sim.trial("cache")
    end = record(world)[-1]["observed"]
    fresh, fixed = end["fresh_control_first_origin_shaped"], end["fixed_path_origin_shaped_after_it"]
    assert fresh["start"] > 30.0 and fixed["start"] > fresh["start"], "an earlier answer on the fixed path shows no origin fetch and is not the comparison"


def test_cache_without_a_baseline_sends_nothing(sim, world):
    sim.rule = lambda url, n: "timeout"
    with pytest.raises(mp.Refused, match="VOID: the trial cache-1-.* is not a result \\(no error was observed on the fixed path within 30 s \\(client failures only establish no baseline\\); nothing was sent"):
        sim.trial("cache")
    assert "address" not in world.state()["sets"] and world.state()["trials"][0]["ended"] == "void"


def test_the_budget_stops_new_trials_and_ends_a_running_one_as_incomplete(sim, world):
    state = mp.load()
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE - 7200 + 900))    # fifteen minutes are left
    mp.save(state)
    with pytest.raises(mp.Refused, match="a wake trial may need 1305 s and 900 s of the run's two hours are left; it is not started"):
        sim.trial("wake")
    assert "trials" not in world.state()
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE + sim.t - 7200 + 900))
    mp.save(state)
    sim.cost = 20.0                                                  # every answer is slower than a probe may be: sixty do not fit
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial steady-1-.* is not a result \\(the run's two hours ended while it observed"):
        sim.trial("steady")
    assert world.state()["trials"][0]["ended"] == "incomplete" and record(world)[-1]["outcome"] == "incomplete"
    with pytest.raises(mp.Refused, match="the run's two hours are over .* no new trial starts; make measure-parked ARGS=--remove"):
        sim.trial("steady")
    world.remove()                                                   # the removal is never asked about the budget
    assert world.state()["removed"]


@pytest.mark.parametrize("what, said", [
    ("an AAAA at the name", "does not hold exactly its routing record"),
    ("a silent name server", "the name server ns-3.awsdns-03.com does not give the measurement name as it must be"),
    ("another answer of the origin", "the origin does not give its recorded answer"),
    ("a drifted distribution", "is not configured as this run wrote down"),
    ("a distribution in progress", "does not read Deployed"),
    ("a pending change", "a change of this run is still pending"),
    ("the address present", "the address is present and this needs it absent"),
])
def test_a_trial_does_not_start_from_a_state_that_is_not_as_written_down(sim, world, what, said):
    state = mp.load()
    if what == "an AAAA at the name":
        world.zones[world.child()]["sets"].append(dns_suite.rr(state["routing"]["name"], "AAAA", ["2001:db8::7"]))
    elif what == "a silent name server":
        real = world.ask
        world.ask = lambda server, name, kind: None if server == "ns-3.awsdns-03.com" else real(server, name, kind)
    elif what == "another answer of the origin":
        world.buckets.clear()
    elif what == "a drifted distribution":
        world.dists[state["distribution"]["id"]]["config"]["Logging"]["Enabled"] = True
    elif what == "a distribution in progress":
        world.dists[state["distribution"]["id"]]["left"] = 5
    elif what == "a pending change":
        world.insync = False
        state["pending"]["/change/C0OTHER"] = "another change of this run"
        mp.save(state)
    else:
        present(world, sim)
    with pytest.raises(mp.Refused, match=said):
        sim.trial("wake")
    assert "trials" not in world.state() and [p for p in sim.probes] == [], "nothing reserved, nothing probed through CloudFront"


def test_an_interrupt_ends_the_trial_with_its_own_end_line_and_a_later_command_reconciles_one_without(sim, world):
    sim.rule = lambda url, n: "interrupt" if n == 15 else None
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-1-.* \\(interrupted\\)"):
        sim.trial("wake")
    state, lines = world.state(), record(world)
    assert lines[-1]["line"] == "trial-end" and lines[-1]["outcome"] == "incomplete" and lines[-1]["summary"]["counts"]
    op = state["sets"]["address"]["creates"][0]
    assert op["change"] and op["confirmed"] is False, "the answer was taken; nothing waited for its confirmation after the interrupt"
    # a command that died without an end line: the next one finds its entry, says so, and waits out its last probe
    sim.rule = None
    state["trials"][0]["ended"] = None
    state["probing"]["active_until"] = BASE + sim.t + 9.0
    mp.save(state)
    waited = sim.t
    with pytest.raises(mp.Refused, match="the address is present and this needs it absent"):
        sim.trial("steady")
    assert sim.t - waited >= 9.0 and world.state()["trials"][0]["ended"] == "incomplete" and "found by a later command" in world.state()["trials"][0]["why"]
    assert world.state()["sets"]["address"]["creates"][0]["confirmed_by"] == "INSYNC", "the interrupted change was settled by reading"
    sim.changes[-1] = (-1e9, "CREATE")
    sim.trial("sleep")                                               # and a trial that starts from the address being present runs
    assert [t["ended"] for t in world.state()["trials"]] == ["incomplete", "valid"], "the interrupted trial stays as it ended"


def test_an_open_change_of_an_earlier_trial_is_settled_by_reading_and_only_when_it_is_confirmed(sim, world, capsys):
    """A change that was PENDING when its trial ended, and one whose id was lost."""
    low_soa(world)
    world.insync = False
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*the change is not confirmed"):
        sim.trial("wake")
    sent = len(dns_suite_changes(world, world.state()))
    with pytest.raises(mp.Refused, match="a change of the address is unresolved, or a change of this run is still pending"):
        sim.trial("sleep")                                           # still PENDING: nothing is admitted
    assert len(world.state()["trials"]) == 1 and world.state()["sets"]["address"]["creates"][0]["confirmed"] is False
    world.insync = True
    sim.changes[-1] = (-1e9, "CREATE")
    capsys.readouterr()
    sim.trial("sleep")
    assert "an earlier change of the address (REQ-594 measure-parked" in capsys.readouterr().out
    state = world.state()
    assert [t["ended"] for t in state["trials"]] == ["incomplete", "valid"] and state["sets"]["address"]["creates"][0]["confirmed_by"] == "INSYNC"
    assert len(dns_suite_changes(world, state)) == sent + 1, "nothing was sent again for the old change: only the new trial's delete"
    # the id lost and the name servers behind: unknown stays unknown; with the id brought back and INSYNC the next trial runs
    real, lag = world.ask, {"on": True}
    world.ask = lambda server, name, kind: [] if lag["on"] and kind == "A" and server in dns_suite.CHILD_SERVERS else real(server, name, kind)
    world.change = "lost-made"
    sim.pause(200.0)
    with pytest.raises(mp.Refused, match="INCOMPLETE: .*the change is not confirmed"):
        sim.trial("wake")
    world.change = "ok"
    with pytest.raises(mp.Refused, match="a change of the address is unresolved"):
        sim.trial("sleep")
    op = world.state()["sets"]["address"]["creates"][1]
    (found,) = [i for i, comment in world.comments.items() if comment == op["marker"]]
    mp.resolve_create("address", change=found, who="igor", wall=lambda: BASE + sim.t)
    sim.changes[-1] = (-1e9, "CREATE")
    with pytest.raises(mp.Refused, match="the name server ns-1.awsdns-01.org does not give the measurement name as it must be \\(with the address\\)"):
        sim.trial("sleep")                                           # settled by INSYNC, and the state is still not as it must be
    lag["on"] = False
    sim.trial("sleep")
    state = world.state()
    assert state["sets"]["address"]["creates"][1]["confirmed_by"] == "INSYNC" and [t["ended"] for t in state["trials"]][-2:] == ["incomplete", "valid"]


def test_the_budget_is_asked_again_after_the_reading_and_right_before_the_change(sim, world):
    """The time the pre-check takes is the run's time too."""
    low_soa(world)
    state = mp.load()
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE - 7200 + 700))    # enough for a wake of 120 s when asked first
    mp.save(state)
    real = sim.tools.observe

    def slow(server, name, kind):
        sim.pause(40.0)                                              # eight reads of 40 s: the pre-check takes 320 s
        return real(server, name, kind)
    sim.tools.observe = slow
    with pytest.raises(mp.Refused, match="a wake trial may need 465 s and 380 s of the run's two hours are left; it is not started"):
        sim.trial("wake")
    assert "trials" not in world.state() and "address" not in world.state()["sets"] and dns_suite_changes(world, world.state()) == []
    # the wall clock set back during the command gives no time: the command's deadline is on its monotonic clock
    sim.tools.observe = real
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE + sim.t - 7200 + 530))
    mp.save(state)
    back, real_reserve = {"by": 0.0}, part.reserve_trial
    sim.tools.wall = lambda: BASE + sim.t - back["by"]

    def stalled(state_, kind, wall):                                 # admitted with time to spare; then the machine stalls ten minutes
        entry = real_reserve(state_, kind, wall)                     # and its wall clock is set back
        sim.pause(600.0)
        back["by"] = 5000.0
        return entry
    part.reserve_trial = stalled
    try:
        with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-1-.* is not a result \\(the run's two hours ended while it observed"):
            sim.trial("wake", unprimed=True)
    finally:
        part.reserve_trial = real_reserve
    assert sim.probes == [], "nothing was probed"
    assert "address" not in world.state()["sets"], "the change was not journalled or sent after the deadline"


def test_a_probe_whose_note_was_written_late_is_not_started_past_the_end_it_promised(sim, world, monkeypatch):
    """The state's write stalls after the probe's latest end was computed."""
    real, stall = mp.save, {"at": 7, "n": 0}

    def slow_save(state):
        real(state)
        if "probing" in state and not state.get("trials", [{}])[-1].get("ended"):
            stall["n"] += 1
            if stall["n"] == stall["at"]:
                sim.pause(13.5)                                      # the write returned thirteen and a half seconds later
            elif stall["n"] == 20:
                sim.pause(9.0)                                       # and once nine seconds later: four are left of the promise
    monkeypatch.setattr(mp, "save", slow_save)
    sim.trial("steady")
    assert sim.not_launched == 1 and len(sim.probes) == 60, "the seventh attempt was not started, and sixty probes were"
    end = record(world)[-1]
    assert end["outcome"] == "valid" and end["observed"]["attempts_not_started"] == 1 and end["observed"]["counts"] == {"fresh error-observed": 60}
    assert all(p["start"] + p["max_time"] <= p["lease"] - 2.0 + 1e-6 for p in sim.probes), "every child's own limit ends before the end written down"
    short = [p for p in sim.probes if p["max_time"] < 8.0]
    assert len(short) == 1 and 1.9 < short[0]["max_time"] < 2.1, "four seconds of the promise left: curl gets two"
    rows = [x for x in record(world) if x["line"] == "probe"]
    assert [(x["reason"], x["launched"]) for x in rows if x["class"] == "client"] == [("not-launched", False)] and len(rows) == 61
    assert part.launch_limits(None, lambda: 0.0, 8.0, 12.0) == (8.0, 12.0) and part.launch_limits(100.0, lambda: 97.6, 8.0, 12.0) == "its promised end was too near"
    assert part.launch_limits(100.0, lambda: 90.0, 8.0, 12.0) == (8.0, 9.0) and part.launch_limits(100.0, lambda: 97.0, 8.0, 12.0) == (1.0, 2.0)
    assert part.launch_limits(100.0, lambda: 50.0, 8.0, 12.0, cutoff=53.0) == (3.0, 12.0), "the window's end cuts the request, without a distance"
    assert part.launch_limits(100.0, lambda: 50.0, 8.0, 12.0, cutoff=50.4) == "the observation window was over"
    ends = part.note_probe(mp.load(), lambda: 500.0, lambda: 40.0)
    assert ends == 53.0 and mp.load()["probing"] == {"last_start": 500.0, "active_until": 513.0, "ended": None}, "the same moment on both clocks"


def test_attempts_that_were_not_started_are_no_observations_and_complete_nothing(sim, world, monkeypatch):
    """With every note written late no probe is started at all."""
    real = mp.save
    stall = {"on": True, "from": None}

    def slow_save(state):
        real(state)
        if stall["on"] and "probing" in state and state["probing"].get("ended") is None and (stall["from"] is None or sim.t >= stall["from"]):
            sim.pause(13.5)
    monkeypatch.setattr(mp, "save", slow_save)
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial steady-1-.* is not a result \\(the required observations were not completed"):
        sim.trial("steady")
    end = record(world)[-1]
    assert sim.probes == [] and end["observed"]["attempts_not_started"] == 120 and end["observed"]["counts"] == {} and end["observed"]["complete"] is False
    # in a window: one attempt that could not be started, and nothing is concluded over it
    low_soa(world)
    stall.update(on=False)
    sim.pause(200.0)
    monkeypatch.setattr(mp, "save", real)
    hit = {"n": 0}

    def once(state):
        real(state)
        if "probing" in state and state["probing"].get("ended") is None:
            hit["n"] += 1
            if hit["n"] == 40:
                sim.pause(13.5)
    monkeypatch.setattr(mp, "save", once)
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-2-.* is not a result \\(the required observations were not completed"):
        sim.trial("wake")
    end = record(world)[-1]["observed"]
    assert end["attempts_not_started"] == 1 and end["complete"] is False and end["recovery"] == "observed", "what was seen is reported; it is not a result"
    assert world.state()["sets"]["address"]["creates"][0]["confirmed"] is True, "the change itself is settled all the same"


def test_nothing_is_started_after_the_windows_end_and_no_answer_from_after_it_counts(sim, world, monkeypatch):
    """A note written two seconds late at second 119 of a 120 s window."""
    low_soa(world)
    sim.lag = 120.5                                                  # CloudFront follows just after the window
    real = mp.save

    def late_at_the_end(state):
        real(state)
        if "probing" in state and state["probing"].get("ended") is None and sim.changes and 118.5 <= sim.t - sim.changes[-1][0] < 120.0:
            sim.pause(2.0)
    monkeypatch.setattr(mp, "save", late_at_the_end)
    sim.trial("wake")
    end = record(world)[-1]
    sent = sim.changes[-1][0]
    assert end["outcome"] == "valid" and end["observed"]["recovery"] == "no origin-shaped answer within 120 s (right-censored)"
    assert max(p["start"] for p in sim.probes) - sent < 120.0 and end["observed"]["attempts_not_started"] == 0
    assert all(x["end"] <= 120.0 for x in record(world) if x["line"] == "probe" and x["role"] == "fresh")
    # a probe that was started inside the window and whose answer is dated after it: kept in the record, not in the result
    rows = [{"role": "fresh", "class": "error-observed", "launched": True, "start": 118.0, "end": 118.1, "n": 1, "path": "/a", "first_byte": 118.05, "pop": None, "ip": None},
            {"role": "fresh", "class": "origin-shaped", "launched": True, "start": 119.8, "end": 120.3, "n": 2, "path": "/b", "first_byte": 120.2, "pop": None, "ip": None}]
    assert [r["n"] for r in part.within(rows, 120.0)] == [1] and part.within(rows + [{**rows[0], "launched": False}], 200.0) == rows
    assert part.observed_whole(rows, 120.0) is True and part.observed_whole(rows + [{**rows[0], "launched": False}], 120.0) is False
    assert part.observed_whole([], 120.0) is False and part.observed_whole(rows[1:], 120.0) is False, "a started probe dated after the window observes nothing of it"


@pytest.mark.parametrize("kind", ["wake", "sleep", "cache"])
def test_a_window_whose_only_answers_are_dated_after_it_is_not_a_result(sim, world, kind):
    """Validity was judged on other rows than the result was made of."""
    low_soa(world)
    if kind == "sleep":
        present(world, sim)
        sim.changes[-1] = (-1e9, "CREATE")
    window = 300.0 if kind == "sleep" else 120.0
    sim.startup = window + 1.0                                       # after the change every child is created just past the window
    with pytest.raises(mp.Refused, match=f"INCOMPLETE: the trial {kind}-1-.* is not a result \\(the required observations were not completed"):
        sim.trial(kind)
    lines = record(world)
    end = lines[-1]["observed"]
    late = [x for x in lines if x["line"] == "probe" and x["role"] in ("fresh", "fixed")]
    assert len(late) == 1 and late[0]["end"] > window, "the late answer is kept in the record"
    assert end["complete"] is False and end["counts"] == {} and end["dated_after_the_window"] == 1 and end["attempts_not_started"] == 0
    entry = world.state()["sets"]["address"]
    op = (entry["deletes"] if kind == "sleep" else entry["creates"])[-1]
    assert op["confirmed"] is True, "the change itself is settled: only the measurement is incomplete"


def test_a_change_that_no_longer_fits_at_its_launch_is_never_sent_and_says_so_itself(sim, world, monkeypatch, capsys):
    """The preparation takes time after the budget was asked."""
    low_soa(world)
    state = mp.load()
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE - 7200 + 480))     # 480 s left; an unprimed wake may need 465
    mp.save(state)
    real = pilot.prepare_address

    def slow(state_, action, trial, wall):
        op = real(state_, action, trial, wall)
        sim.pause(100.0)                                             # the name's reading and the journal took a hundred seconds
        return op
    monkeypatch.setattr(pilot, "prepare_address", slow)
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-1-.* is not a result \\(the run's two hours ended while it observed"):
        sim.trial("wake", unprimed=True)
    state = world.state()
    (op,) = state["sets"]["address"]["creates"]
    assert op["never_sent"]["why"] == "the run's two hours could no longer hold what must follow the change" and op["change"] is None
    assert dns_suite_changes(world, state) == [] and sim.spawned[-1] == "trial-over" and sim.probes == [], "no request, no probe"
    assert [x["phase"] for x in record(world) if x["line"] == "change"] == ["journalled", "never-sent"]
    assert mp.open_op(state["sets"]["address"]) is None and pilot.address_state(state) == "absent", "not an open change: it never went out"
    assert not any("an open change of the address" in line for line in part.status_lines(state, lambda: BASE + sim.t))
    capsys.readouterr()
    mp.status(lambda *a: world.ask(*a), lambda *a: world.look(*a))   # the whole --status
    said = capsys.readouterr().out
    assert "create 1 of the address record (REQ-594 measure-parked" in said and "was journalled and never sent: the run's two hours could no longer hold" in said
    assert "nothing went out and nothing is to resolve" in said and "UNRESOLVED" not in said
    assert "absent (0 create(s) and 0 delete(s) sent; 1 journalled and never sent)" in said
    monkeypatch.setattr(pilot, "prepare_address", real)
    # a journal line that cannot be kept: the request is not started either, and the entry says why
    state["began"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(BASE + sim.t - 600))
    mp.save(state)
    real_write = part.Record.write

    def no_journal_line(self, line, /, **fields):
        if line == "change" and fields.get("phase") == "journalled":
            raise part.EvidenceLost("a change line of the record could not be written (OSError)")
        return real_write(self, line, **fields)
    monkeypatch.setattr(part.Record, "write", no_journal_line)
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial wake-2-.*a change line of the record could not be written"):
        sim.trial("wake", unprimed=True)
    state = world.state()
    assert "could not be written" in state["sets"]["address"]["creates"][1]["never_sent"]["why"] and dns_suite_changes(world, state) == []
    monkeypatch.setattr(part.Record, "write", real_write)
    sim.trial("wake", unprimed=True)                                 # and the next trial is free to send its own
    state = world.state()
    assert [bool(a.get("never_sent")) for a in state["sets"]["address"]["creates"]] == [True, True, False] and state["trials"][-1]["ended"] == "valid"
    present_op = state["sets"]["address"]["creates"][2]
    assert present_op["seq"] == 3 and present_op["confirmed"] is True
    state = mp.load()
    unsent = pilot.prepare_address(state, "DELETE", "t", lambda: BASE)   # a delete that was journalled and never started
    unsent["never_sent"] = {"at": BASE, "why": "as a trial marks it"}
    mp.save(state)
    gone = pilot.send_address(state, "DELETE", "t", lambda: BASE)
    assert gone["of"] == present_op["marker"] and gone["seq"] == 5, "an entry that never went out is no change: the create is still the latest"


def test_the_end_of_a_trial_starts_no_new_look_and_does_not_leave_one_running(sim, world, monkeypatch):
    """Regression case."""
    low_soa(world)
    sim.look_delay = 50.0
    sim.trial("wake")
    looks = [x for x in sim.spawned if x == "look"]
    lines = record(world)
    assert len([x for x in lines if x["line"] == "dns"]) == len(looks), "every look that was started ended and is in the record"
    assert sim.started_last_look_at <= 120.0, "none was started after the window"
    present_again = lambda: sim.changes.__setitem__(-1, (-1e9, "CREATE"))   # noqa: E731
    present_again()
    sim.look_delay = 500.0                                           # a look that outlasts everything it may take
    with pytest.raises(mp.Refused, match="INCOMPLETE: the trial sleep-2-.* is not a result \\(a look at Route 53 and the name servers had not ended"):
        sim.trial("sleep")
    assert world.state()["trials"][1]["ended"] == "incomplete"
    # with a real thread: the look is waited for, and the command does not come back before it ended
    import threading
    release, ended = threading.Event(), []

    def look():
        release.wait(5.0)
        ended.append(True)
        return {"change": None, "status": None, "servers": {}}
    run = part.Trial({"routing": {"name": "x"}, "zone": {"servers": []}, "endpoint": {"address": "a"}}, {"id": "t"}, None, part.Tools(), lambda: 100.0)
    run.write = lambda line, /, **fields: None
    run.sender, run.answer_at, run.action = object(), 0.0, "CREATE"
    run.monitor = part.Worker(look)
    threading.Timer(0.3, release.set).start()
    run.finish()
    assert ended == [True] and run.monitor is None and run.left_running is None and run.closing is True
    run.collect()
    assert run.monitor is None, "after the end nothing is started"


def test_status_names_every_trial_an_open_change_a_cut_segment_and_what_is_left_of_the_budget(sim, world, capsys):
    low_soa(world)
    sim.trial("steady")
    world.change = "lost"
    with pytest.raises(mp.Refused, match="INCOMPLETE"):
        sim.trial("wake")
    world.change = "ok"
    state = mp.load()
    part.reserve_trial(state, "sleep", lambda: BASE)                 # reserved, and the command died before its start line
    state["trials"].append({"id": "wake-4-0badc0de", "kind": "wake", "reserved_at": BASE, "started": True, "ended": None})
    state["stream"]["closed"].append({"segment": 1, "bytes": 4711, "whole": False})
    mp.save(state)
    calls = len(world.calls)
    lines = part.status_lines(mp.load(), lambda: BASE + sim.t + 30.0)
    assert world.calls[calls:] == [], "from the state alone"
    assert lines[0].startswith("trial steady-1-") and lines[0].endswith(": valid")
    assert "trial wake-2-" in lines[1] and "incomplete (the change is not confirmed" in lines[1]
    assert lines[2].endswith("reserved; it did not begin") and lines[3] == "trial wake-4-0badc0de: began and has no end written: interrupted, incomplete"
    assert "an open change of the address (REQ-594 measure-parked" in lines[4] and "CREATE) does not read as applied; no trial starts" in lines[4]
    assert lines[5] == "the record's segment 1 was left with a line that is not whole (4711 bytes kept as they are)"
    assert lines[6].startswith("this run's last probe started 3") and " s of the run's two hours are left for trials" in lines[7]
    capsys.readouterr()
    mp.status(lambda *a: world.ask(*a), lambda *a: world.look(*a))
    assert "trial steady-1-" in capsys.readouterr().out, "--status prints them"


def test_the_removal_waits_out_a_probe_a_killed_command_may_have_left(sim, world, capsys):
    sim.trial("steady")
    state = mp.load()
    state["probing"]["active_until"] = BASE + sim.t + 7.0            # the command was killed while a probe ran
    mp.save(state)
    waited, first = [], len(world.calls)
    mp.remove(lambda s: waited.append((s, len(world.calls))), lambda: sim.t, lambda *a: world.ask(*a), lambda: BASE + sim.t)
    assert waited[0] == (7.0, first), "the wait comes before the removal's first call"
    assert "may still be running; waiting 7 s before anything is removed" in capsys.readouterr().out and world.state()["removed"]


def test_every_probe_of_a_trial_is_started_holding_the_commands_lock(sim, world):
    with mp.locked():
        held = mp.lock_fds()
        sim.trial("steady")
    assert held and all(p["keep"] == held for p in sim.probes) and len(sim.probes) == 60


def test_a_note_a_killed_command_left_counts_as_probing_until_now(sim, world):
    low_soa(world)
    sim.trial("steady")
    state = mp.load()
    state["probing"]["ended"] = None                                 # the command was killed during its last probe
    mp.save(state)
    sim.pause(500.0)                                                 # long ago by the time written beforehand
    with pytest.raises(mp.Refused, match="--unprimed needs 120 s without a probe of this run; 0 s have passed"):
        sim.trial("wake", unprimed=True)
    assert BASE + sim.t - 1.0 < world.state()["probing"]["ended"] <= BASE + sim.t, "its end is taken as now, by the command that found it"
    sim.pause(121.0)
    sim.trial("wake", unprimed=True)


def test_main_runs_a_trial_under_the_lock(sim, world, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(part, "trial", lambda kind, unprimed=False: called.append((kind, unprimed)))
    assert mp.main(["--trial", "wake", "--unprimed"]) == 0 and mp.main(["--trial", "sleep"]) == 0 and called == [("wake", True), ("sleep", False)]
    assert mp.main(["--trial"]) == 2 and mp.main(["--trial", "wake", "--fast"]) == 2 and "--trial <kind> [--unprimed]" in capsys.readouterr().err
    import fcntl
    with open(world.path.with_name(world.path.name + ".lock"), "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert mp.main(["--trial", "wake"]) == 1 and "another measure-parked command is running" in capsys.readouterr().err
    assert len(called) == 2
