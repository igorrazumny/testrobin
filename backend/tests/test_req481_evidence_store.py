"""REQ-481: backend/evidence_store.py keeps a run's pictures, record and report so that no reader mixes revisions.

The store runs against a stand-in S3 client that keeps objects with ETags, applies If-None-Match and If-Match as S3
does (412 when the condition does not hold), and fails with botocore-shaped errors: a code and a status, or no
response at all for a timeout. Faults are scripted per call: "before" (the call fails and nothing is stored),
"after" (it is stored and the answer is lost), a code such as AccessDenied or SlowDown, and a hook that lets another
writer in between a read and a write.
"""
import hashlib
import io
import json

import pytest

from backend import evidence_store as es

RUN = "3f0c2d1e-5a6b-4c7d-8e9f-0a1b2c3d4e5f"
PNG = b"\x89PNG picture bytes"
SHA = hashlib.sha256(PNG).hexdigest()


class Refused(Exception):
    def __init__(self, code, status):
        super().__init__(f"An error occurred ({code})")
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class Timeout(Exception):
    """As botocore's ReadTimeoutError: no response at all."""


class S3:
    def __init__(self):
        self.objects, self.calls, self.faults, self.between, self.n = {}, [], [], None, 0
        self.metadata = {}

    def fault(self, operation, how, key_part=""):
        self.faults.append([operation, how, key_part])

    def _fault(self, operation, key):
        for f in self.faults:
            if f[0] == operation and f[2] in key:
                self.faults.remove(f)
                return f[1]
        return None

    def get_object(self, Bucket, Key, Range=None):
        assert Bucket == "evidence" and Range in (None, "bytes=0-0")
        self.calls.append(("get", Key))
        how = self._fault("get", Key)
        if how == "timeout":
            raise Timeout()
        if how:
            raise Refused(how, 403 if how == "AccessDenied" else 503)
        if Key not in self.objects:
            raise Refused("NoSuchKey", 404)
        body, etag = self.objects[Key]
        if self.between:
            hook, self.between = self.between, None
            hook()
        return {"Body": io.BytesIO(body[:1] if Range else body), "ETag": etag, "Metadata": dict(self.metadata.get(Key, {}))}

    def put_object(self, Bucket, Key, Body, ContentType, IfNoneMatch=None, IfMatch=None, Metadata=None):
        assert Bucket == "evidence" and (IfNoneMatch == "*") != (IfMatch is not None), "every write is conditional"
        # as S3: metadata is short text, keys in lower case
        assert Metadata is None or all(isinstance(k, str) and isinstance(v, str) and k == k.lower() for k, v in Metadata.items())
        self.calls.append(("put", Key))
        how = self._fault("put", Key)
        if how == "before":
            raise Timeout()
        if how == "ConditionalRequestConflict":
            raise Refused(how, 409)
        if how and how != "after":
            raise Refused(how, 403 if how == "AccessDenied" else 503)
        if IfNoneMatch and Key in self.objects:
            raise Refused("PreconditionFailed", 412)
        if IfMatch and (Key not in self.objects or self.objects[Key][1] != IfMatch):
            raise Refused("PreconditionFailed", 412)
        self.n += 1
        self.objects[Key] = (bytes(Body), f'"etag-{self.n}"')
        self.metadata[Key] = dict(Metadata or {})
        if how == "after":
            raise Timeout()
        return {"ETag": self.objects[Key][1]}

    def record(self):
        return json.loads(self.objects[f"runs/{RUN}/record.json"][0])


@pytest.fixture
def s3():
    return S3()


@pytest.fixture
def store(s3):
    return es.EvidenceStore("evidence", s3)


def record(sequence, final=False, **more):
    return {"sequence": sequence, "final": final, "durable": True, **more}


# --- keys -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["_proof", "../x", "", "3f0c2d1e5a6b4c7d8e9f0a1b2c3d4e5f", "not-a-uuid", RUN + "/x", None])
def test_only_a_uuid_names_a_run(store, bad):
    with pytest.raises((ValueError, AttributeError, TypeError)):
        store.prefix(bad)


def test_a_runs_objects_live_under_its_own_prefix(store):
    assert store.prefix(RUN) == f"runs/{RUN}/" and store.prefix(RUN.upper()) == f"runs/{RUN}/"


def test_without_a_bucket_there_is_no_store():
    assert es.from_environment({}) is None and es.from_environment({"EVIDENCE_BUCKET": ""}) is None
    assert es.from_environment({"EVIDENCE_BUCKET": "evidence"}, client=object()).bucket == "evidence"
    with pytest.raises(ValueError):
        es.EvidenceStore("", object())


# --- pictures --------------------------------------------------------------------------------------------------------

def test_a_picture_is_stored_once_under_its_hash(store, s3):
    store.put_image(RUN, SHA, PNG)
    store.put_image(RUN, SHA.upper(), PNG)   # again: already there, nothing rewritten
    assert s3.objects == {f"runs/{RUN}/images/{SHA}.png": (PNG, '"etag-1"')}
    read = store.read_image(RUN, SHA)
    assert read.state == "stored" and read.data == PNG


def test_bytes_that_do_not_have_the_hash_are_refused_before_anything_is_sent(store, s3):
    with pytest.raises(ValueError, match="do not have the hash"):
        store.put_image(RUN, SHA, PNG + b"!")
    with pytest.raises(ValueError, match="SHA-256"):
        store.put_image(RUN, "../../x", PNG)
    assert s3.calls == []


def test_a_picture_whose_answer_was_lost_is_settled_by_reading_back(store, s3):
    s3.fault("put", "after")
    store.put_image(RUN, SHA, PNG)
    assert [c[0] for c in s3.calls] == ["put", "put", "get"] and len(s3.objects) == 1


@pytest.mark.parametrize("how", ["AccessDenied", "SlowDown", "ConditionalRequestConflict", "before"])
def test_a_picture_that_cannot_be_shown_stored_is_unavailable(store, s3, how):
    for _ in range(es.ATTEMPTS + 1):   # the store never accepts it
        s3.fault("put", how)
    with pytest.raises(es.Unavailable, match="the picture could not be stored"):
        store.put_image(RUN, SHA, PNG)
    assert s3.objects == {}


@pytest.mark.parametrize("how", ["ConditionalRequestConflict", "before", "SlowDown"])
def test_a_conflict_or_a_failure_says_nothing_of_what_is_stored_and_the_picture_is_tried_again(store, s3, how):
    s3.fault("put", how)
    store.put_image(RUN, SHA, PNG)
    assert s3.objects[f"runs/{RUN}/images/{SHA}.png"][0] == PNG   # really stored, not merely believed
    assert [c[0] for c in s3.calls] == ["put", "put"]


def test_something_else_under_a_pictures_name_is_never_taken_for_it(store, s3):
    s3.objects[f"runs/{RUN}/images/{SHA}.png"] = (b"other bytes", '"x"')
    s3.fault("put", "ConditionalRequestConflict")
    s3.fault("put", "ConditionalRequestConflict")
    with pytest.raises(es.Unavailable, match="not what the name says"):
        store.put_image(RUN, SHA, PNG)


# --- the record --------------------------------------------------------------------------------------------------------

def test_the_record_moves_only_forward(store, s3):
    assert store.write_record(RUN, record(0)) == "written"
    assert store.write_record(RUN, record(1, steps=["a"])) == "written"
    assert store.write_record(RUN, record(1, steps=["other"])) == "superseded"   # not higher than the stored one: stop
    assert store.write_record(RUN, record(0)) == "superseded"
    assert s3.record() == record(1, steps=["a"])
    read = store.read_record(RUN)
    assert read.state == "stored" and read.data == record(1, steps=["a"])


def test_a_late_step_save_never_overwrites_the_final_record_and_a_final_record_is_not_reopened(store, s3):
    store.write_record(RUN, record(0))
    assert store.write_record(RUN, record(3, final=True, narrative="done")) == "written"
    assert store.write_record(RUN, record(7)) == "superseded"                        # a later sequence, not final
    assert store.write_record(RUN, record(9, final=True, narrative="again")) == "superseded"   # nor another final
    assert store.write_record(RUN, record(3, final=True, narrative="other")) == "superseded"
    assert store.write_record(RUN, record(3, final=True, narrative="done")) == "written"       # the same one: stored
    assert s3.record() == record(3, final=True, narrative="done")


@pytest.mark.parametrize("stale", [2, 5])   # Lower than, and equal to, the stored sequence
def test_a_stale_final_record_never_overwrites_newer_steps(store, s3, stale):
    store.write_record(RUN, record(0))
    store.write_record(RUN, record(5, steps=[1, 2, 3, 4, 5]))
    assert store.write_record(RUN, record(stale, final=True, steps=[1, 2])) == "superseded"
    assert s3.record() == record(5, steps=[1, 2, 3, 4, 5])
    assert store.write_record(RUN, record(6, final=True, steps=[1, 2, 3, 4, 5])) == "written"   # a final newer than them


def test_a_stale_final_record_that_loses_the_race_still_stops(store, s3):   # the retry after the failed condition
    store.write_record(RUN, record(1))
    key = f"runs/{RUN}/record.json"
    s3.between = lambda: s3.objects.__setitem__(key, (json.dumps(record(5, steps=5)).encode(), '"other-writer"'))
    assert store.write_record(RUN, record(2, final=True, steps=2)) == "superseded"
    assert s3.record() == record(5, steps=5)


def test_every_write_of_the_record_is_conditional_on_what_was_read(store, s3):
    store.write_record(RUN, record(0))
    # between this writer's read and its write, another writer stores sequence 5
    key = f"runs/{RUN}/record.json"
    s3.between = lambda: s3.objects.__setitem__(key, (json.dumps(record(5)).encode(), '"other-writer"'))
    assert store.write_record(RUN, record(2)) == "superseded"   # its PUT met 412; reading again, 5 is newer
    assert s3.record() == record(5)
    s3.between = lambda: s3.objects.__setitem__(key, (json.dumps(record(6)).encode(), '"other-writer-2"'))
    assert store.write_record(RUN, record(8)) == "written"       # 412 once, then over the 6 it read next
    assert s3.record() == record(8)


def test_two_writers_creating_the_record_at_once_leave_one(store, s3):
    key = f"runs/{RUN}/record.json"
    first = es.EvidenceStore.read_record
    calls = {"n": 0}

    def racing_read(self, run_id):
        answer = first(self, run_id)
        calls["n"] += 1
        if calls["n"] == 1:   # the other writer creates it right after this one saw nothing
            s3.objects[key] = (json.dumps(record(0, by="other")).encode(), '"other"')
        return answer
    es.EvidenceStore.read_record = racing_read
    try:
        assert store.write_record(RUN, record(0, by="me")) == "superseded"
    finally:
        es.EvidenceStore.read_record = first
    assert s3.record()["by"] == "other"


def test_a_record_write_whose_answer_was_lost_is_read_back_not_written_again(store, s3):
    s3.fault("put", "after")
    assert store.write_record(RUN, record(0)) == "written"
    assert [c[0] for c in s3.calls] == ["get", "put", "get"] and s3.record() == record(0)


def test_a_record_write_that_failed_before_storing_is_tried_again_under_its_condition(store, s3):
    s3.fault("put", "before")
    assert store.write_record(RUN, record(0)) == "written"
    assert [c[0] for c in s3.calls] == ["get", "put", "get", "put"]


@pytest.mark.parametrize("how", ["AccessDenied", "SlowDown", "timeout"])
def test_a_record_that_cannot_be_read_is_never_written_over(store, s3, how):
    store.write_record(RUN, record(4))
    s3.fault("get", how)
    with pytest.raises(es.Unavailable, match="could not be read"):
        store.write_record(RUN, record(5))
    assert s3.record() == record(4) and [c[0] for c in s3.calls][-1] == "get"


def test_a_store_that_keeps_refusing_ends_as_unavailable(store, s3):
    for _ in range(es.ATTEMPTS):
        s3.fault("put", "SlowDown")
    with pytest.raises(es.Unavailable, match="after 4 tries"):
        store.write_record(RUN, record(0))
    assert s3.objects == {}


@pytest.mark.parametrize("bad", [{}, {"sequence": -1}, {"sequence": "3"}, {"sequence": True}, {"sequence": 1.5}, []])
def test_a_record_without_a_usable_sequence_is_refused(store, s3, bad):
    with pytest.raises(ValueError, match="sequence"):
        store.write_record(RUN, bad)
    assert s3.calls == []


def test_a_stored_record_that_does_not_parse_is_unavailable_not_absent(store, s3):
    s3.objects[f"runs/{RUN}/record.json"] = (b"{not json", '"x"')
    assert store.read_record(RUN).state == "unavailable"
    with pytest.raises(es.Unavailable):
        store.write_record(RUN, record(1))
    assert s3.objects[f"runs/{RUN}/record.json"][0] == b"{not json"


# --- the report --------------------------------------------------------------------------------------------------------

def test_the_report_is_published_once_and_everyone_gets_the_stored_bytes(store, s3):
    assert store.publish_report(RUN, b"%PDF first") == b"%PDF first"
    assert store.publish_report(RUN, b"%PDF from a newer renderer") == b"%PDF first"   # the canonical document
    assert store.read_report(RUN).data == b"%PDF first"


def test_a_report_whose_answer_was_lost_is_the_one_that_is_stored(store, s3):
    s3.fault("put", "after")
    assert store.publish_report(RUN, b"%PDF first") == b"%PDF first"
    assert len(s3.objects) == 1


@pytest.mark.parametrize("put, get", [("before", None), ("SlowDown", None), ("ConditionalRequestConflict", None),
                                      ("after", "SlowDown"), ("AccessDenied", "AccessDenied")])
def test_a_report_that_cannot_be_shown_stored_is_unavailable_so_nothing_is_served(store, s3, put, get):
    for _ in range(es.ATTEMPTS):   # the store never accepts it, or never says what it holds
        s3.fault("put", put)
    if get:
        s3.fault("get", get)
    with pytest.raises(es.Unavailable, match="could not be published"):
        store.publish_report(RUN, b"%PDF first")


@pytest.mark.parametrize("how", ["ConditionalRequestConflict", "before"])
def test_a_report_met_by_a_conflict_is_tried_again_and_really_stored(store, s3, how):   # the same rule, for the report too
    s3.fault("put", how)
    assert store.publish_report(RUN, b"%PDF first") == b"%PDF first"
    assert s3.objects[f"runs/{RUN}/report.pdf"][0] == b"%PDF first"


# --- reading: three answers, never confused ----------------------------------------------------------------------------

@pytest.mark.parametrize("read", ["read_record", "read_report"])
def test_absent_is_only_what_s3_calls_absent(store, s3, read):
    assert getattr(store, read)(RUN).state == "absent"
    for how in ("AccessDenied", "SlowDown", "InternalError", "timeout"):
        s3.fault("get", how)
        answer = getattr(store, read)(RUN)
        assert answer.state == "unavailable" and answer.cause in (how, "Timeout") and answer.data is None


def test_a_missing_picture_is_absent_and_a_refused_one_unavailable(store, s3):
    assert store.read_image(RUN, SHA).state == "absent"
    s3.fault("get", "AccessDenied")
    assert store.read_image(RUN, SHA).state == "unavailable"


# --- the seal (the worker's rule 8) ------------------------------------------------------------------------------------
def test_a_seal_is_written_once_and_read_as_stored_and_no_seal_reads_absent(store, s3):
    assert store.read_seal(RUN).state == "absent"
    store.seal(RUN)
    store.seal(RUN)                                                   # again: the one that is there settles it
    assert store.read_seal(RUN).state == "stored" and s3.objects[f"runs/{RUN}/complete.json"][0] == es.SEAL
    assert [c for c in s3.calls if c == ("put", f"runs/{RUN}/complete.json")] and s3.n == 1


def test_a_seal_whose_answer_is_lost_is_settled_by_reading_back_and_one_that_cannot_be_told_raises(store, s3):
    s3.fault("put", "after", "complete.json")                         # it landed; the answer did not arrive
    store.seal(RUN)
    assert store.read_seal(RUN).state == "stored"
    del s3.objects[f"runs/{RUN}/complete.json"]
    s3.fault("put", "after", "complete.json")
    s3.fault("get", "AccessDenied", "complete.json")                  # landed, and the read-back is refused: unknown
    with pytest.raises(es.Unavailable):
        store.seal(RUN)
    assert f"runs/{RUN}/complete.json" in s3.objects


def test_a_seal_that_cannot_be_read_or_is_no_seal_is_unavailable_never_absent(store, s3):
    store.seal(RUN)
    s3.fault("get", "SlowDown", "complete.json")
    assert store.read_seal(RUN).state == "unavailable"
    s3.objects[f"runs/{RUN}/complete.json"] = (b"{}", '"x"')
    assert store.read_seal(RUN).state == "unavailable"
