"""REQ-481: backend/evidence_codec.py turns an evidence record into what is stored and back without loss.

A record is built through the app's own EvidenceRecord (add_step_evidence, finalize), stored form and back, and
compared attribute by attribute, slots included, so a field added to the record later is covered without a change
here. Pictures leave the record as their own bytes under their SHA-256 and come back as the same data URLs.
"""
import base64
import hashlib
import json

import pytest

from backend import evidence_codec as codec
from backend.evidence import EvidenceRecord, StepEvidence

PNG_A, PNG_B, PNG_C = b"\x89PNG before", b"\x89PNG after", b"\x89PNG marker"


def url(data, head="data:image/png"):
    return head + ";base64," + base64.b64encode(data).decode()


def a_record():
    record = EvidenceRecord("3f0c2d1e-5a6b-4c7d-8e9f-0a1b2c3d4e5f", "Login works", "login.txt", initiated_by="a@b.example",
                            mode="headless", config_id="cfg-7", testrobin_version="2026.11.17", script_text="Open the page",
                            app_name="Shop", app_url="https://shop.example")
    record.browser = "Chromium 141.0, 1280x1024"
    record.add_step_evidence(
        {"step_number": 1, "intent": "open", "user_text": "Open the page", "action_type": "navigate", "target": "/",
         "value": None, "expected_result": "the page shows", "criterion_source": "user"},
        {"status": "passed", "started_at": 100.5, "finished_at": 103.25, "verification_method": "visual",
         "args": {"summary": "opened"}, "step_summary": "The page opened.",
         "evidence": {"before_screenshot": url(PNG_A), "after_screenshot": url(PNG_B), "marker_screenshot": url(PNG_C),
                      "before_at": 100.6, "after_at": 103.1, "actions": 2, "capture_semantics": 2,
                      "actions_done": [{"tool": "type_text", "args": {"text": "hunter2", "x": 3}, "result": "ok", "at": 101.0}],
                      "before_dom": "<html>", "after_dom": "<html><body>"}})
    record.add_step_evidence(
        {"step_number": 2, "intent": "check", "expected_result": "a greeting", "criterion_source": "inferred"},
        {"status": "failed", "error": "no greeting", "evidence": {"missing": {"after": "the page closed"}, "not_run": False,
                                                                  "capture_semantics": 2, "actions": 0}})
    record.steps[1].hitl_intervention = {"decision": "skip"}
    record.finalize()
    record.execution_summary = "One step passed and one failed: the greeting never appeared."
    return record


def same(a, b):
    assert {k: v for k, v in vars(a).items() if k != "steps"} == {k: v for k, v in vars(b).items() if k != "steps"}
    assert len(a.steps) == len(b.steps)
    for x, y in zip(a.steps, b.steps):
        for name in StepEvidence.__slots__:
            assert getattr(x, name) == getattr(y, name), name


def test_a_record_comes_back_as_it_went_in():
    record = a_record()
    stored, images = codec.to_stored(record, 3, final=True)
    assert (stored["schema"], stored["sequence"], stored["final"], stored["durable"]) == (1, 3, True, True)
    text = json.dumps(stored)                       # what is stored is this text
    back, missing = codec.from_stored(json.loads(text), images.get)
    assert missing == []
    same(record, back)
    assert back.to_dict() == record.to_dict() and back.get_screenshots() == record.get_screenshots()
    assert back.report_ready() is record.report_ready()


def test_what_a_report_needs_is_all_there_after_the_round_trip():   # the plan's list, section 3 step 4
    record = a_record()
    stored, images = codec.to_stored(record, 3, final=True)
    back, _ = codec.from_stored(json.loads(json.dumps(stored)), images.get)
    first = back.steps[0]
    assert back.execution_summary.startswith("One step passed") and back.narrative_state == record.narrative_state
    assert (first.before_at, first.after_at, first.started_at, first.finished_at) == (100.6, 103.1, 100.5, 103.25)
    assert first.screenshot_hashes == {"before": hashlib.sha256(PNG_A).hexdigest(), "after": hashlib.sha256(PNG_B).hexdigest(),
                                       "marker": hashlib.sha256(PNG_C).hexdigest()}
    assert (first.criterion_source, back.steps[1].criterion_source, first.verification_method) == ("user", "inferred", "visual")
    assert (back.config_id, back.testrobin_version, back.mode, back.browser) == ("cfg-7", "2026.11.17", "headless", "Chromium 141.0, 1280x1024")
    assert back.steps[1].missing == {"after": "the page closed"} and back.steps[1].hitl_intervention == {"decision": "skip"}


def test_pictures_leave_the_record_as_their_own_bytes_under_their_hash():
    stored, images = codec.to_stored(a_record(), 1)
    assert images == {hashlib.sha256(p).hexdigest(): p for p in (PNG_A, PNG_B, PNG_C)}
    step = stored["steps"][0]
    assert step["before_screenshot"] == {"picture": {"sha256": hashlib.sha256(PNG_A).hexdigest(), "head": "data:image/png"}}
    text = json.dumps(stored)
    assert base64.b64encode(PNG_A).decode() not in text and len(text) < 6000
    assert stored["steps"][1]["before_screenshot"] == {"value": None} and stored["final"] is False


def test_the_same_picture_twice_is_one_object():
    record = a_record()
    record.steps[1].before_screenshot = record.steps[0].after_screenshot
    _, images = codec.to_stored(record, 1)
    assert len(images) == 3


def test_what_is_stored_holds_what_the_record_holds_and_nothing_more_of_typed_text():
    """REQ-573 clause 7 as the record keeps it: no typed text in its recorded actions. The script as run, a step's
    value and the closing call's arguments are in the record, and so in what is stored:
    the codec removes nothing and adds no other copy."""
    record = a_record()
    record.script_text = "Type 'in-the-script' into the field"
    record.steps[0].value = "in-the-value"
    record.steps[0].tool_args = {"summary": "typed in-the-args"}
    stored, _ = codec.to_stored(record, 1)
    text = json.dumps(stored)
    assert "hunter2" not in text and stored["steps"][0]["actions_done"][0]["args"] == {"x": 3, "text_chars": 7}
    assert text.count("in-the-script") == 1 and text.count("in-the-value") == 1 and text.count("in-the-args") == 1


@pytest.mark.parametrize("value", ["data:image/png;base64,not base64!", "data:image/png;base64,AAAA\n", "data:image/png;base64,",
                                   "https://example.test/x.png", "data:text/plain,hello", "data:image/png;base64,QQ",
                                   "data:image/png;base64,QR=="])   # decodes, but encodes back as QQ==
def test_a_picture_field_that_would_not_survive_being_taken_apart_stays_in_the_record(value):
    record = a_record()
    record.steps[0].before_screenshot = value
    stored, images = codec.to_stored(record, 1)
    assert stored["steps"][0]["before_screenshot"] == {"value": value} and len(images) == 2
    back, missing = codec.from_stored(json.loads(json.dumps(stored)), images.get)
    assert back.steps[0].before_screenshot == value and missing == []


def test_a_picture_that_cannot_be_loaded_is_named_and_its_field_left_empty():
    record = a_record()
    stored, images = codec.to_stored(record, 1)
    gone = hashlib.sha256(PNG_B).hexdigest()
    wrong = hashlib.sha256(PNG_C).hexdigest()
    load = lambda name: None if name == gone else (b"other bytes" if name == wrong else images[name])   # noqa: E731
    back, missing = codec.from_stored(stored, load)
    assert missing == [{"step": 1, "field": "after_screenshot", "picture": gone},
                       {"step": 1, "field": "marker_screenshot", "picture": wrong}]
    assert back.steps[0].after_screenshot is None and back.steps[0].marker_screenshot is None
    assert back.steps[0].before_screenshot == record.steps[0].before_screenshot
    assert back.steps[0].screenshot_hashes == record.steps[0].screenshot_hashes   # the record still says what it had


@pytest.mark.parametrize("spoil", ["object", "nan", "int-key", "bytes"])
def test_a_value_json_cannot_carry_is_refused_not_stored_as_something_else(spoil):
    record = a_record()
    record.steps[0].tool_args = {"object": {"x": object()}, "nan": {"x": float("nan")}, "int-key": {1: "one"},
                                 "bytes": {"x": b"raw"}}[spoil]
    with pytest.raises(ValueError, match="cannot be stored|would not come back"):
        codec.to_stored(record, 1)


@pytest.mark.parametrize("bad", [None, [], {}, {"schema": 2, "record": {}, "steps": []}, {"schema": 1, "steps": []},
                                 {"schema": 1, "record": {}, "steps": []},   # an empty record is no record
                                 {"schema": 1, "record": {}, "steps": [{"step_number": 1}]},
                                 {"schema": 1, "record": {}, "steps": "x"}])
def test_something_that_is_not_a_stored_record_of_this_schema_is_refused(bad):
    with pytest.raises(ValueError):
        codec.from_stored(bad, lambda name: None)


def test_every_attribute_a_record_or_a_step_carries_is_stored():   # a field added later is covered or this fails
    record = a_record()
    record.something_new = {"added": "later"}
    stored, images = codec.to_stored(record, 1)
    assert set(stored["record"]) == set(vars(record)) - {"steps"}
    assert all(set(step) == set(StepEvidence.__slots__) for step in stored["steps"])
    back, _ = codec.from_stored(stored, images.get)
    assert back.something_new == {"added": "later"}


@pytest.mark.parametrize("literal", [
    {"capture_error": "closed"},
    {"picture": hashlib.sha256(PNG_B).hexdigest(), "head": "data:image/png", "keep": "literal"},
    {"picture": {"sha256": hashlib.sha256(PNG_B).hexdigest(), "head": "data:image/png"}},   # exactly a reference's shape
    {"value": "x"}, ["a", 1], 7, True,
])
def test_a_dictionary_or_anything_else_in_a_picture_field_comes_back_as_itself(literal):
    record = a_record()
    record.steps[0].before_screenshot = literal
    stored, images = codec.to_stored(record, 1)
    assert stored["steps"][0]["before_screenshot"] == {"value": literal}
    back, missing = codec.from_stored(json.loads(json.dumps(stored)), images.get)
    assert back.steps[0].before_screenshot == literal and missing == []
    assert type(back.steps[0].before_screenshot) is type(literal)


def spoiled(change):
    stored, images = codec.to_stored(a_record(), 1)
    change(stored)
    return stored, images


@pytest.mark.parametrize("name", ["run_id", "finished_at", "narrative_state", "created_at", "overall_status"])
def test_a_stored_record_without_an_attribute_every_record_carries_is_refused(name):
    stored, images = spoiled(lambda s: s["record"].pop(name))
    with pytest.raises(ValueError, match=name):
        codec.from_stored(stored, images.get)


def test_what_is_required_follows_the_class():
    assert codec.REQUIRED == set(vars(EvidenceRecord("r", "t", "s"))) - {"steps"} and "run_id" in codec.REQUIRED


@pytest.mark.parametrize("field", [
    {"picture": {"sha256": "ab" * 32}},                                  # no head
    {"picture": {"sha256": "ab" * 32, "head": 3}},
    {"picture": {"sha256": "../x", "head": "data:image/png"}},
    {"picture": {"sha256": "AB" * 32, "head": "data:image/png"}},
    {"picture": {"sha256": "ab" * 32, "head": "data:image/png", "more": 1}},
    {"picture": "ab" * 32}, {"picture": {}, "value": 1}, {}, "data:image/png;base64,QQ==", None,
])
def test_a_stored_picture_field_of_any_other_shape_is_refused_as_a_value_error(field):   # never a KeyError
    stored, images = spoiled(lambda s: s["steps"][0].__setitem__("before_screenshot", field))
    with pytest.raises(ValueError, match="neither a value nor a reference"):
        codec.from_stored(stored, images.get)


@pytest.mark.parametrize("name", ["steps", "not an attribute", "__dict__", "__class__", "__init__", "__slots__",
                                  "to_dict", "report_ready", "finalize", "add_step_evidence", "get_screenshots",
                                  "_private", "_status_counts", "", "1x"])
def test_a_stored_name_that_is_no_data_attributes_is_refused_before_anything_is_set(name):
    for value in ({}, None, "invalid"):
        stored, images = spoiled(lambda s: s["record"].__setitem__(name, value))
        with pytest.raises(ValueError, match="no data attribute"):
            codec.from_stored(stored, images.get)


def test_every_name_of_the_class_is_refused_and_every_required_one_admitted():
    assert all(not codec.admissible(name) for name in dir(EvidenceRecord))
    assert all(codec.admissible(name) for name in codec.REQUIRED) and codec.admissible("something_new")


@pytest.mark.parametrize("name", ["_private", "__weird__", "to_dict"])
def test_a_record_carrying_such_a_name_is_refused_when_it_is_stored_too(name):   # nothing stored is refused later
    record = a_record()
    vars(record)[name] = 1
    with pytest.raises(ValueError, match="cannot be stored"):
        codec.to_stored(record, 1)


def test_what_comes_back_is_a_record_whose_methods_are_its_classs():
    stored, images = codec.to_stored(a_record(), 2, final=True)
    back, _ = codec.from_stored(stored, images.get)
    assert type(back) is EvidenceRecord and back.to_dict.__func__ is EvidenceRecord.to_dict
    assert set(vars(back)) == codec.REQUIRED | {"steps"}


def test_what_to_stored_returns_shares_nothing_with_the_record():   # for a worker that saves later
    record = a_record()
    record.steps[0].tool_args = {"list": [1, 2]}
    stored, _ = codec.to_stored(record, 1)
    record.steps[0].tool_args["list"].append(3)
    record.steps[0].actions_done[0]["args"]["x"] = 99
    record.title = "changed"
    assert stored["steps"][0]["tool_args"] == {"list": [1, 2]} and stored["record"]["title"] == "Login works"
    assert stored["steps"][0]["actions_done"][0]["args"]["x"] == 3
