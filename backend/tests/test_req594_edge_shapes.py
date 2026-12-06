"""REQ-594 step 6 part 5: the distribution's two shapes (deploy/aws/edge_shapes.py; the edge tool's contract v .4,
section 1; its code design v3, section 1), and the two helpers extracted for it: setup-edge.py's managed_problems()
and edge_check.send(). The configuration is the edge-check suite's, shaped as CloudFront gave it on 2026-12-01 with
AWS's own fields; the modules are loaded as they are. TC-REQ-594-93."""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
AWS = HERE.parents[1] / "deploy" / "aws"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


shapes = load("edge_shapes", AWS / "edge_shapes.py")
setup_edge = load("setup_edge_helper", AWS / "setup-edge.py")
check_suite = load("edge_check_suite_for_shapes", HERE / "test_req594_edge_check.py")
config, SENTINEL = check_suite.config, check_suite.SENTINEL


def test_the_configuration_as_read_is_the_alb_shape_and_its_origin_shape_round_trips_exactly():
    alb = config()
    assert setup_edge.managed_problems(alb) == [] and shapes.ours(alb) == "none" and shapes.classify(alb) == "alb"
    origin = shapes.to_origin(alb)
    assert shapes.ours(origin) == "all" and shapes.classify(origin) == "origin"
    assert shapes.to_alb(origin) == alb and alb == config()            # back exactly, and the argument is not changed


def test_the_origin_shape_adds_exactly_the_three_entries_and_keeps_everything_else():
    alb = config()
    origin = shapes.to_origin(alb)
    added = origin["Origins"]["Items"][-1]
    lb = alb["Origins"]["Items"][0]
    assert origin["Origins"]["Quantity"] == 3 and origin["Origins"]["Items"][:2] == alb["Origins"]["Items"]    # appended last
    assert (added["Id"], added["DomainName"], added["CustomOriginConfig"]["HTTPSPort"], added["ConnectionAttempts"], added["ConnectionTimeout"]) == (
        "testrobin-origin", "origin.app.testrobin.ai", 8443, 1, 2)
    assert added["CustomHeaders"] == lb["CustomHeaders"] and added["CustomOriginConfig"]["OriginReadTimeout"] == lb["CustomOriginConfig"]["OriginReadTimeout"]
    assert origin["DefaultCacheBehavior"]["TargetOriginId"] == "testrobin-origin"
    assert origin["CustomErrorResponses"] == {"Quantity": 3, "Items": [{"ErrorCode": code, "ResponsePagePath": "/_wake/page", "ResponseCode": "503",
                                                                        "ErrorCachingMinTTL": 0} for code in (502, 503, 504)]}
    rest = lambda c: {k: v for k, v in c.items() if k not in ("Origins", "DefaultCacheBehavior", "CustomErrorResponses")}      # noqa: E731
    assert rest(origin) == rest(alb)
    assert {k: v for k, v in origin["DefaultCacheBehavior"].items() if k != "TargetOriginId"} == {k: v for k, v in alb["DefaultCacheBehavior"].items() if k != "TargetOriginId"}


def test_unrelated_configuration_is_kept_both_ways_even_where_setup_edge_does_not_manage_it():
    odd = config()
    odd["Comment"], odd["Logging"]["Enabled"] = "changed by hand", True                 # not the template's: the shape is other
    there = shapes.to_origin(odd)
    assert there["Comment"] == "changed by hand" and there["Logging"]["Enabled"] is True and shapes.to_alb(there) == odd
    assert shapes.classify(odd) == "other" and shapes.classify(there) == "other"


def conflict(change):
    c = config()
    change(c)
    return c


def add_origin(c, **more):
    c["Origins"]["Items"].append(dict(shapes.origin_of(c), **more))
    c["Origins"]["Quantity"] += 1


CONFLICTS = {
    "our origin without the default pointed at it": lambda c: add_origin(c),
    "the default pointed at our id without the origin": lambda c: c["DefaultCacheBehavior"].update(TargetOriginId="testrobin-origin"),
    "our error responses alone": lambda c: c.update(CustomErrorResponses=shapes.errors()),
    "edge-check's origin at the origin name": lambda c: add_origin(c, Id="testrobin-origin-check"),
    "our id at another address": lambda c: add_origin(c, DomainName="elsewhere.example.com"),
    "a behaviour that targets our origin": lambda c: c["CacheBehaviors"]["Items"].append(dict(c["CacheBehaviors"]["Items"][0], PathPattern="/x", TargetOriginId="testrobin-origin")),
    "error responses of someone else": lambda c: c.update(CustomErrorResponses={"Quantity": 1, "Items": [{"ErrorCode": 404, "ResponsePagePath": "/404",
                                                                                                             "ResponseCode": "404", "ErrorCachingMinTTL": 10}]}),
}


@pytest.mark.parametrize("what", list(CONFLICTS))
def test_an_entry_of_ours_that_is_not_exactly_ours_is_refused_both_ways_and_reads_as_other(what):
    c = conflict(CONFLICTS[what])
    before = copy.deepcopy(c)
    for change in (shapes.to_origin, shapes.to_alb):
        with pytest.raises(shapes.Conflict):
            change(c)
    assert shapes.classify(c) == "other" and c == before


@pytest.mark.parametrize("part", ["the origin", "the error responses", "the default behaviour"])
def test_an_origin_shape_changed_in_one_of_its_entries_is_no_shape_of_ours(part):
    c = shapes.to_origin(config())
    if part == "the origin":
        c["Origins"]["Items"][-1]["ConnectionTimeout"] = 10
    elif part == "the error responses":
        c["CustomErrorResponses"]["Items"][0]["ErrorCachingMinTTL"] = 300
    else:
        c["DefaultCacheBehavior"]["TargetOriginId"] = "testrobin-alb"
    assert shapes.classify(c) == "other"
    with pytest.raises(shapes.Conflict):
        shapes.to_alb(c)


def test_the_origin_shape_needs_the_wake_route_where_its_errors_lead():
    c = config()
    c["Origins"]["Items"] = c["Origins"]["Items"][:1]
    c["Origins"]["Quantity"], c["CacheBehaviors"] = 1, {"Quantity": 0}
    assert shapes.classify(c) == "alb"
    with pytest.raises(shapes.Conflict, match="no /_wake"):
        shapes.to_origin(c)


def test_the_fingerprint_takes_only_the_method_lists_as_sets():
    c, same = config(), config()
    same["DefaultCacheBehavior"]["AllowedMethods"]["Items"].reverse()
    same["CacheBehaviors"]["Items"][0]["AllowedMethods"]["CachedMethods"]["Items"].reverse()
    assert shapes.fingerprint(c) == shapes.fingerprint(same)
    reordered = config()
    reordered["CacheBehaviors"]["Items"].append(dict(reordered["CacheBehaviors"]["Items"][0], PathPattern="/_other*"))
    swapped = copy.deepcopy(reordered)
    swapped["CacheBehaviors"]["Items"].reverse()
    assert shapes.fingerprint(reordered) != shapes.fingerprint(swapped)                  # cache behaviours are ordered
    changed = config()
    changed["Origins"]["Items"][0]["CustomOriginConfig"]["OriginReadTimeout"] = 61
    assert shapes.fingerprint(changed) != shapes.fingerprint(c) and len(shapes.fingerprint(c)) == 64


@pytest.mark.parametrize("live", [None, [], "config", {"Origins": []}, {"Origins": {"Items": "x"}}, {"DefaultCacheBehavior": 7}])
def test_managed_problems_is_total_and_the_command_keeps_its_answer(tmp_path, live):
    assert setup_edge.managed_problems(live)                              # something, never an exception
    assert setup_edge.managed_problems(config()) == []
    path = tmp_path / "live.json"
    path.write_text(json.dumps(config()))
    assert setup_edge.managed(str(path)) == "the distribution holds only what this script manages"
    path.write_text(json.dumps(dict(config(), Comment="by hand")))
    with pytest.raises(SystemExit, match="does not manage: config.Comment"):
        setup_edge.managed(str(path))


@pytest.mark.parametrize("live", [None, [], {"DefaultCacheBehavior": 7}, {"DefaultCacheBehavior": {}, "Origins": "x"}])
def test_the_shapes_read_a_configuration_of_another_form_as_other(live):
    assert shapes.classify(live) == "other"


def test_edge_check_sends_the_stored_file_as_it_is_and_its_own_update_still_removes_its_folder(monkeypatch, tmp_path):
    edge = check_suite.edge
    seen = []

    def once(*args):
        path = args[args.index("--distribution-config") + 1][len("file://"):]
        seen.append((args[args.index("--if-match") + 1], Path(path).read_text(), Path(path).parent))
        return 0, json.dumps("E2NEW"), ""
    monkeypatch.setattr(edge.origin_, "once", once)
    stored = tmp_path / "artifact.json"
    stored.write_text('{"exact": "bytes"}')
    assert edge.send("EXAMPLEDIST001", "E1OLD", stored) == ("accepted", "E2NEW") and seen[-1][:2] == ("E1OLD", '{"exact": "bytes"}')
    assert stored.read_text() == '{"exact": "bytes"}'                     # the stored artifact stays
    assert edge.update("EXAMPLEDIST001", "E1OLD", {"a": SENTINEL}) == ("accepted", "E2NEW") and not seen[-1][2].exists()
