"""REQ-594 step 6 part 5: the rehearsal on a disposable distribution (the edge contract v .6, section 12): the
throwaway's exact profile (deploy/aws/edge_rehearsal.py, edge_fixture_shape.rehearsal_intended), the rehearsal binding,
and the inhibitor edge#inhibit (deploy/aws/edge_route.py): SET inside a rehearsal's acquisition, CLEARED inside a
rehearsal --to-alb's done, read as one snapshot, settled positive evidence first. The module is loaded as it is; its aws
entry is the table stand-in (backend/tests/edge_table.py). TC-REQ-594-94."""
import copy
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import edge_table  # noqa: E402

spec = importlib.util.spec_from_file_location("edge_route_rehearsal_suite", HERE.parents[1] / "deploy" / "aws" / "edge_route.py")
route = importlib.util.module_from_spec(spec)
spec.loader.exec_module(route)
reh = route.rehearsal_
MACHINE = hashlib.sha256(b"6A1B2C3D-0000-4000-8000-00000000ABCD").hexdigest()
PROD, THROW, RUN = "EXAMPLEDIST001", "E3REHEARSALX01", "a1b2c3d4"
HOST, OAC, HEADER = "abcdefghijklmnopqrstuvwxyz012345.lambda-url.us-east-2.on.aws", "EXAMPLEOAC0002", "0123456789abcdef" * 2 + "01234567"
BOUND = {"account": "123456789012", "region": "us-east-2", "table": "testrobin-lifecycle", "distribution": PROD, "machine": MACHINE}


def record(**more):
    n = reh.fixture_shape.names(RUN)
    state = {"kind": "rehearsal", "run": RUN, "account": "123456789012", "region": "us-east-2", "machine": MACHINE, "header": HEADER,
             "created": "2026-12-08T03:00:00Z", "removed": False, "ops": [],
             "resources": {"distribution": {"id": THROW, "arn": f"arn:aws:cloudfront::123456789012:distribution/{THROW}", "domain": "d1abc2def3.cloudfront.net",
                                            "reference": n["reference"]}, "url": {"host": HOST}, "oac": {"id": OAC}}}
    state.update(more)
    return state


def profile():
    return reh.Profile(record(), route.shapes)


def rbound():
    return dict(BOUND, distribution=THROW, rehearsal=RUN, profile=profile().digest)


@pytest.fixture
def table(monkeypatch, tmp_path):
    t = edge_table.Table()
    monkeypatch.setattr(route, "STATE", tmp_path / "edge_routes")
    monkeypatch.setattr(route.aws_, "aws", t)
    monkeypatch.setitem(route.PROFILE, "now", route.Production())
    return t


def plain(t, pk):
    got = t.items.get(pk)
    return {k: route.rec.plain(v) for k, v in got.items()} if got else None


# --- the profile (12.1) -------------------------------------------------------------------------------------------

def test_the_profile_is_the_recorded_throwaway_exactly_both_ways_and_production_reads_it_as_other():
    p = profile()
    assert p.classify(p.alb) == "alb" and p.classify(p.origin) == "origin"
    assert route.shapes.classify(p.alb) == "other"                           # production's shape: the alias is missing
    assert p.alb["Aliases"] == {"Quantity": 0} and p.alb["ViewerCertificate"] == {"CloudFrontDefaultCertificate": True} and p.alb["WebACLId"] == ""
    alb = {o["Id"]: o for o in p.alb["Origins"]["Items"]}
    assert alb["testrobin-alb"]["DomainName"] == HOST and alb["testrobin-alb"]["CustomHeaders"]["Items"][0]["HeaderValue"] == HEADER
    assert alb["testrobin-wake"]["OriginAccessControlId"] == OAC and "OriginAccessControlId" not in alb["testrobin-alb"]
    production = route.shapes.setup_edge.template("r", "alb.example", "arn:cert", "arn:acl", "v" * 40, HOST, OAC)
    assert p.classify(production) == "other"


@pytest.mark.parametrize("change", ["host", "access control", "header", "alias", "comment"])
def test_an_altered_throwaway_that_fits_the_generic_shape_reads_other(change):
    """Setup-edge.py's self-derived template accepts another host, header or access control."""
    p, config = profile(), copy.deepcopy(profile().alb)
    origins = {o["Id"]: o for o in config["Origins"]["Items"]}
    if change == "host":
        origins["testrobin-alb"]["DomainName"] = "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz.lambda-url.us-east-2.on.aws"
    elif change == "access control":
        origins["testrobin-wake"]["OriginAccessControlId"] = "E9OTHER0000000"
    elif change == "header":
        origins["testrobin-alb"]["CustomHeaders"]["Items"][0]["HeaderValue"] = "f" * 40
    elif change == "alias":
        config["Aliases"] = {"Quantity": 1, "Items": ["other.example"]}
    else:
        config["Comment"] = "something else"
    assert p.classify(config) == "other" and p.classify(route.shapes.to_origin(config)) == "other"


def test_the_read_takes_only_the_recorded_throwaway_with_no_alternate_name():
    p = profile()
    good = {"ETag": "E1", "Distribution": {"Id": THROW, "ARN": p.arn, "DomainName": p.domain, "Status": "Deployed", "DistributionConfig": copy.deepcopy(p.alb)}}
    assert p.read(copy.deepcopy(good))[:2] == ("Deployed", "E1")
    for broken in ({"Id": PROD}, {"ARN": "arn:other"}, {"DomainName": "x.cloudfront.net"}):
        bad = copy.deepcopy(good)
        bad["Distribution"].update(broken)
        with pytest.raises(ValueError):
            p.read(bad)
    for config_change in ({"Aliases": {"Quantity": 1, "Items": ["app.testrobin.ai"]}}, {"CallerReference": "edge-fixture-ffffffff"}, {"Comment": "x"}):
        bad = copy.deepcopy(good)
        bad["Distribution"]["DistributionConfig"].update(config_change)
        with pytest.raises(ValueError):
            p.read(bad)


@pytest.mark.parametrize("more, why", [({"kind": "fixture"}, "not a rehearsal"), ({"removed": True}, "removed"), ({"retiring": True}, "being removed"),
                                       ({"created": None}, "not created"), ({"account": "111111111111"}, "is of account"),
                                       ({"machine": "0" * 64}, "another machine"), ({"header": "short"}, "header"),
                                       ({"run": "XYZ"}, "run is not")])
def test_a_record_that_is_not_a_created_rehearsal_of_this_account_region_and_machine_binds_nothing(more, why):
    assert why in reh.unusable(record(**more), "123456789012", "us-east-2", MACHINE)
    assert reh.unusable(record(), "123456789012", "us-east-2", MACHINE) is None


def test_a_record_naming_another_runs_distribution_or_no_host_binds_nothing():
    state = record()
    state["resources"]["distribution"]["reference"] = "edge-fixture-ffffffff"
    assert "another run's reference" in reh.unusable(state, "123456789012", "us-east-2", MACHINE)
    state = record()
    state["resources"]["url"] = {}
    assert "function URL" in reh.unusable(state, "123456789012", "us-east-2", MACHINE)


# --- the binding (12.2) -------------------------------------------------------------------------------------------

def binding_world(monkeypatch, tmp_path, state):
    path = tmp_path / "edge-fixture.json"
    path.write_text(json.dumps(state))
    monkeypatch.setattr(reh, "FIXTURE", path)
    monkeypatch.setattr(route.aws_, "asked", lambda what, *args: {"Account": "123456789012"})
    monkeypatch.setattr(route.edge_check, "find", lambda: PROD)
    monkeypatch.setitem(route.PROFILE, "now", route.Production())


def test_the_rehearsal_binding_names_the_throwaway_its_run_and_its_profile_and_sets_the_view(monkeypatch, tmp_path):
    binding_world(monkeypatch, tmp_path, record())
    bound = route.binding(identify=lambda: MACHINE, rehearsal=True)
    assert bound == rbound() and route.bound_form(bound) is None
    assert route.profile().rehearsal == RUN and route.profile().wake_page == "https://d1abc2def3.cloudfront.net/_wake/page"
    assert route.binding(identify=lambda: MACHINE) == BOUND and route.profile().rehearsal is None      # production's view again


def test_the_rehearsal_binding_refuses_the_production_distribution_and_an_unusable_record(monkeypatch, tmp_path):
    state = record()
    state["resources"]["distribution"]["id"] = PROD
    binding_world(monkeypatch, tmp_path, state)
    with pytest.raises(route.Refused, match="carries app.testrobin.ai"):
        route.binding(identify=lambda: MACHINE, rehearsal=True)
    binding_world(monkeypatch, tmp_path, record(machine="0" * 64))
    with pytest.raises(route.Refused, match="another machine"):
        route.binding(identify=lambda: MACHINE, rehearsal=True)
    assert route.profile().rehearsal is None


@pytest.mark.parametrize("bound, why", [(dict(BOUND, rehearsal="xyz", profile="0" * 64), "rehearsal binding"),
                                        (dict(BOUND, rehearsal=RUN), "rehearsal binding"),
                                        (dict(BOUND, rehearsal=None, profile=None), "rehearsal binding"),
                                        ({k: v for k, v in BOUND.items() if k != "machine"}, "machine")])
def test_a_malformed_rehearsal_member_is_unreadable_never_taken_for_production(bound, why):
    assert why in route.bound_form(bound)
    assert route.bound_form(BOUND) is None and route.bound_form(rbound()) is None


def test_a_rehearsal_operation_never_resumes_under_productions_binding_nor_the_reverse(table):
    op = route.acquire("origin", rbound(), "igor", 1.0)
    with pytest.raises(route.Busy):
        route.resume(op.ident, dict(BOUND))
    route.change(op, "cancelled", 2.0, ("claimed",))
    prod = route.acquire("origin", dict(BOUND), "igor", 3.0)
    with pytest.raises(route.Busy):
        route.resume(prod.ident, rbound())


# --- the inhibitor (12.3) -----------------------------------------------------------------------------------------

def test_a_rehearsals_acquisition_sets_the_inhibitor_in_the_same_transaction_and_productions_does_not(table):
    op = route.acquire("origin", rbound(), "igor", 1.0)
    c, i = plain(table, "edge#route"), plain(table, "edge#inhibit")
    assert c["id"] == op.ident and c["bound"]["rehearsal"] == RUN and len(table.transactions) == 1
    assert i["inhibit"] is True and i["run"] == RUN and i["operation"] == op.ident and i["version"] == 1 and i["w"] == c["w"]
    route.change(op, "cancelled", 2.0, ("claimed",))                              # a cancel leaves it set
    assert plain(table, "edge#inhibit")["inhibit"] is True
    prod = route.acquire("alb", dict(BOUND), "igor", 3.0)                         # production: one conditional write, no inhibitor
    assert plain(table, "edge#inhibit")["inhibit"] is True and plain(table, "edge#inhibit")["operation"] == op.ident and len(table.transactions) == 1
    assert prod.item["bound"] == BOUND


def test_the_same_runs_acquisition_keeps_it_set_and_another_runs_is_refused(table):
    op = route.acquire("origin", rbound(), "igor", 1.0)
    route.change(op, "done", 2.0, ("claimed",))
    again = route.acquire("alb", rbound(), "igor", 3.0)
    i = plain(table, "edge#inhibit")
    assert i["inhibit"] is True and i["operation"] == again.ident and i["version"] == 2
    route.change(again, "cancelled", 4.0, ("claimed",))
    other = dict(rbound(), rehearsal="ffffffff")
    with pytest.raises(route.Refused, match="inhibited by the rehearsal of run a1b2c3d4"):
        route.acquire("origin", other, "igor", 5.0)
    assert plain(table, "edge#route")["id"] == again.ident


@pytest.mark.parametrize("mode", ["lost-applied", "lost", "late"])
def test_a_lost_acquisition_is_settled_by_its_mark_on_either_item_and_applies_at_most_once(table, mode):
    table.tx_script = [mode]
    op = route.acquire("origin", rbound(), "igor", 1.0)
    i, c = plain(table, "edge#inhibit"), plain(table, "edge#route")
    assert c["id"] == op.ident and i["operation"] == op.ident and i["version"] == 1 and c["version"] == 1
    lines = op.record.lines()
    assert [line["outcome"] for line in lines if line["what"] == "acquisition"][-1] == "ok"


def test_done_at_a_quiet_alb_clears_the_inhibitor_in_the_same_transaction_otherwise_it_stays(table):
    op = route.acquire("alb", rbound(), "igor", 1.0)
    route.change(op, "alb", 2.0, ("claimed",))
    assert route.done_clearing(op, 3.0, ("alb",), lambda: False) is False
    assert plain(table, "edge#route")["phase"] == "done" and plain(table, "edge#inhibit")["inhibit"] is True
    op = route.acquire("alb", rbound(), "igor", 4.0)
    route.change(op, "alb", 5.0, ("claimed",))
    assert route.done_clearing(op, 6.0, ("alb",), lambda: True) is True
    c, i = plain(table, "edge#route"), plain(table, "edge#inhibit")
    assert c["phase"] == "done" and i["inhibit"] is False and i["cleared_by"] == op.ident and i["w"] == c["w"] and i["version"] == 3


def test_a_done_with_an_inhibitor_that_is_not_its_own_writes_nothing(table):
    op = route.acquire("alb", rbound(), "igor", 1.0)
    route.change(op, "alb", 2.0, ("claimed",))
    table.items["edge#inhibit"]["operation"] = {"S": "f" * 32}
    with pytest.raises(route.Unreadable, match="not set by operation"):
        route.done_clearing(op, 3.0, ("alb",), lambda: True)
    assert plain(table, "edge#route")["phase"] == "alb"


def lost_done(table):
    """A rehearsal's done with the clear APPLIED and its answer lost every time: the run ends unresolved."""
    op = route.acquire("alb", rbound(), "igor", 1.0)
    route.change(op, "alb", 2.0, ("claimed",))
    table.tx_script = ["lost-applied"]
    real, calls = route.joint, []

    def joint():                                   # the check before it reads; the read that would settle it fails
        calls.append(1)
        if len(calls) > 1:
            raise route.Unreadable("the read failed")
        return real()
    route.joint = joint
    try:
        with pytest.raises(route.Unreadable, match="the read failed"):
            route.done_clearing(op, 3.0, ("alb",), lambda: True)
    finally:
        route.joint = real
    assert plain(table, "edge#route")["phase"] == "done" and plain(table, "edge#inhibit")["inhibit"] is False
    assert route.unresolved(op.record, "done and clear") is not None
    return op


def test_a_lost_done_and_clear_then_a_production_acquisition_is_settled_by_the_inhibitors_mark(table):
    """The production acquisition replaces edge#route's mark; edge#inhibit still carries ours."""
    op = lost_done(table)
    prod = route.acquire("alb", dict(BOUND), "igor", 4.0)
    assert plain(table, "edge#route")["id"] == prod.ident
    found = route.reconcile()
    assert found == [(op.ident, "done and clear", "ok")] and route.unresolved(op.record, "done and clear") is None
    assert plain(table, "edge#route")["id"] == prod.ident and plain(table, "edge#inhibit")["inhibit"] is False     # the newer operation unchanged


def test_a_lost_done_and_clear_then_a_later_same_run_cycle_is_superseded_never_called_never_applied(table):
    op = lost_done(table)
    later = route.acquire("origin", rbound(), "igor", 4.0)                  # its own reconcile settles the old one first
    lines = op.record.lines()
    outcome = [line["outcome"] for line in lines if line["what"] == "done and clear"][-1]
    assert outcome == "ok"                                                  # read before the newer SET: its marks were there
    assert plain(table, "edge#inhibit")["operation"] == later.ident and plain(table, "edge#inhibit")["inhibit"] is True


def test_with_every_mark_of_ours_overwritten_the_outcome_is_superseded(table):
    op = lost_done(table)
    route.change(route.acquire("origin", dict(BOUND), "igor", 4.0), "cancelled", 5.0, ("claimed",))       # edge#route's mark replaced
    table.items["edge#inhibit"]["w"] = {"S": "e" * 32}                     # and edge#inhibit's, by a later transition
    table.items["edge#inhibit"]["version"] = {"N": "9"}
    assert route.reconcile() == [(op.ident, "done and clear", "superseded")]
    assert [line["outcome"] for line in op.record.lines() if line["what"] == "done and clear"][-1] == "superseded"


def test_an_old_set_arriving_after_a_newer_same_run_cycle_cannot_apply_and_regresses_nothing(table):
    """An old SET, then the return's clear, then a newer SET of the same run, then the old
    SET's frozen request again: its versions are past, it fails, and the inhibitor keeps the newer cycle's."""
    first = route.acquire("origin", rbound(), "igor", 1.0)
    old = [line for line in first.record.lines() if line["what"] == "acquisition attempt"][0]
    route.change(first, "done", 2.0, ("claimed",))
    back = route.acquire("alb", rbound(), "igor", 3.0)
    route.change(back, "alb", 4.0, ("claimed",))
    route.done_clearing(back, 5.0, ("alb",), lambda: True)
    newer = route.acquire("origin", rbound(), "igor", 6.0)
    before = plain(table, "edge#inhibit")
    outcome, detail = route.sent(Path(old["path"]), 2)
    assert outcome == "cancelled" and detail == ["ConditionalCheckFailed", "ConditionalCheckFailed"]
    assert plain(table, "edge#inhibit") == before and before["operation"] == newer.ident and before["inhibit"] is True


def test_an_unresolved_acquisition_is_settled_before_a_new_one_is_formed(table):
    """A later invocation settles the old frozen acquisition first; a new id only once the old one is excluded."""
    table.tx_script = ["lost"] * route.TRIES                                # never applied, never answered
    with pytest.raises(route.Unreadable, match="without a known outcome"):
        route.acquire("origin", rbound(), "igor", 1.0)
    assert plain(table, "edge#route") is None
    with pytest.raises(route.Busy, match="held by operation"):              # its frozen request is sent again and applies
        route.acquire("origin", rbound(), "igor", 2.0)
    held = plain(table, "edge#route")
    assert held["phase"] == "claimed" and plain(table, "edge#inhibit")["operation"] == held["id"]


def test_the_joint_read_is_one_snapshot_and_an_incomplete_or_malformed_one_is_unreadable(table):
    route.acquire("origin", rbound(), "igor", 1.0)
    (rv, ritem), (iv, iitem) = route.joint()
    assert rv == 1 and iv == 1 and ritem["w"] == iitem["w"]
    table.tget_script = ["fail"]
    with pytest.raises(route.Unreadable, match="could not be read together"):
        route.joint()
    table.items["edge#inhibit"]["inhibit"] = {"S": "yes"}
    with pytest.raises(route.Unreadable, match="not of this tool's form"):
        route.joint()
    with pytest.raises(route.Unreadable, match="not of this tool's form"):
        route.inhibitor()


def test_a_rehearsal_view_reads_only_its_own_throwaway(table):
    with pytest.raises(route.Refused, match="bound to E3REHEARSALX01"):
        route.Rehearsal(profile()).read(PROD)


def test_the_wake_page_is_read_through_the_bound_distributions_own_domain(monkeypatch):
    asked = []
    monkeypatch.setitem(route.PROFILE, "now", route.Rehearsal(profile()))
    assert route.wake_page(get=lambda url: asked.append(url) or 200) is None
    monkeypatch.setitem(route.PROFILE, "now", route.Production())
    assert route.wake_page(get=lambda url: asked.append(url) or 200) is None
    assert asked == ["https://d1abc2def3.cloudfront.net/_wake/page", "https://app.testrobin.ai/_wake/page"]


def test_an_incomplete_snapshot_is_unreadable_never_an_absent_item(table):
    route.acquire("origin", rbound(), "igor", 1.0)
    table.tget_script = ["short"]
    with pytest.raises(route.Unreadable, match="two items in order"):
        route.joint()


# --- v .7, section 12.7: a named operation's own writes are settled before ownership ---

def lost_acquisition(table, applied):
    """A rehearsal acquisition whose answer never came: applied (and the settling read failed) or never applied."""
    real = route.joint
    if applied:
        table.tx_script, calls = ["lost-applied"], []

        def joint():
            calls.append(1)
            if len(calls) > 1:
                raise route.Unreadable("the read failed")
            return real()
        route.joint = joint
    else:
        table.tx_script = ["lost"] * route.TRIES
    try:
        with pytest.raises(route.Unreadable):
            route.acquire("origin", rbound(), "igor", 1.0)
    finally:
        route.joint = real
    ident = next(route.STATE.glob("*.jsonl")).stem
    assert route.unresolved(route.Record(ident), "acquisition")
    return ident


@pytest.mark.parametrize("applied", [False, True])
def test_a_cancel_settles_the_named_operations_lost_acquisition_first_and_then_cancels_its_claim(table, applied):
    """Cancel read ownership first and refused, and the frozen acquisition applied later."""
    ident = lost_acquisition(table, applied)
    assert (plain(table, "edge#route") is not None) == applied
    route.cancel(ident, rbound(), 2.0)
    held = plain(table, "edge#route")
    assert held["id"] == ident and held["phase"] == "cancelled" and plain(table, "edge#inhibit")["inhibit"] is True      # a cancel never clears (12.3)
    assert route.unresolved(route.Record(ident), "acquisition") is None and route.reconcile() == []
    attempt = [line for line in route.Record(ident).lines() if line["what"] == "acquisition attempt"][0]
    assert route.sent(Path(attempt["path"]), 2)[0] == "cancelled"            # the frozen request cannot apply any more


@pytest.mark.parametrize("applied", [False, True])
def test_a_resume_by_id_settles_the_lost_acquisition_first_and_then_holds_its_claim(table, applied):
    ident = lost_acquisition(table, applied)
    op = route.resume(ident, rbound())
    assert op.item["phase"] == "claimed" and op.version == 1 and plain(table, "edge#inhibit")["operation"] == ident and route.reconcile() == []


@pytest.mark.parametrize("applied", [False, True])
def test_a_superseded_acquisition_is_said_unconfirmed_never_never_acquired_and_nothing_is_written(table, applied):
    """Applied and then both marks overwritten, or never applied and overtaken: the same evidence, the same words."""
    ident = lost_acquisition(table, applied)
    if applied:                                    # its claim ended and both items were written again since, by other transitions
        table.items["edge#route"].update(id={"S": "d" * 32}, phase={"S": "cancelled"}, version={"N": "3"}, w={"S": "c" * 32})
        table.items["edge#inhibit"].update(version={"N": "3"}, w={"S": "b" * 32}, operation={"S": "d" * 32})
    else:
        route.change(route.acquire("origin", dict(BOUND), "igor", 4.0), "cancelled", 5.0, ("claimed",))
    before, sent_before = copy.deepcopy(table.items), len(table.transactions)
    for command in (lambda: route.cancel(ident, rbound(), 6.0), lambda: route.resume(ident, rbound())):
        with pytest.raises(route.Busy, match=r"outcome unconfirmed \(superseded\); it cannot apply now; there is no current claim") as said:
            command()
        assert "never acquired" not in str(said.value) and "never applied" not in str(said.value)
    assert table.items == before and len(table.transactions) == sent_before
    assert [line["outcome"] for line in route.Record(ident).lines() if line["what"] == "acquisition"][-1] == "superseded"


def test_a_production_operation_is_resumed_as_before_with_nothing_settled(table):
    op = route.acquire("origin", dict(BOUND), "igor", 1.0)
    again = route.resume(op.ident, dict(BOUND))
    assert again.version == op.version and again.item["phase"] == "claimed" and len(table.transactions) == 0


# --- v .11: the origins by their Id (the first live run met CloudFront's own order) -----------------------------------

def cloudfront_order(config):
    """As CloudFront answered the live update of 2026-12-15: the origin the update added comes first."""
    got = copy.deepcopy(config)
    items = got["Origins"]["Items"]
    got["Origins"]["Items"] = [items[-1]] + items[:-1]
    return got


def test_the_origin_shape_in_cloudfronts_own_order_of_origins_is_still_the_origin_shape():
    p = profile()
    seen = cloudfront_order(p.origin)
    assert [o["Id"] for o in seen["Origins"]["Items"]] != [o["Id"] for o in p.origin["Origins"]["Items"]]
    assert p.classify(seen) == "origin" and p.classify(cloudfront_order(seen)) == "origin"
    assert p.classify(cloudfront_order(p.alb)) == "alb"


@pytest.mark.parametrize("change", [lambda items: items.append(copy.deepcopy(items[0])),          # an Id twice
                                    lambda items: items[0].update(Id="another"),                  # an Id not in the intent
                                    lambda items: items.pop(),                                    # one missing
                                    lambda items: items[0].update(OriginPath="/x"),               # an origin itself changed
                                    lambda items: items[0].update(Id=None),                       # an Id of another type
                                    lambda items: items[1].update(Id=7),
                                    lambda items: items[0].update(Id=["testrobin-alb"]),          # unhashable
                                    lambda items: items[2].update(Id={"x": 1}),
                                    lambda items: items.__setitem__(0, "not an origin")])
def test_reordering_never_hides_an_origin_twice_missing_foreign_or_changed(change):
    p = profile()
    seen = cloudfront_order(p.origin)
    change(seen["Origins"]["Items"])
    assert p.classify(seen) == "other"

