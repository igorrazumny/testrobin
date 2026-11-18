"""REQ-481: where a finished run's evidence is kept, so it survives deploys, restarts and Spot replacements.

Plan: revision 5, section 2 items 3 and 6. One S3 bucket (EVIDENCE_BUCKET,
made by deploy/aws/setup-evidence.sh), reached with the task's own role. This module only stores and reads; when it
is called, and for which runs (never a demo visitor's, REQ-612), is decided by its callers.

Objects of one run, written so that no reader can mix revisions:
- runs/<id>/images/<sha256>.png  a picture under the hash of its own bytes, created once. It can never change
  under its name, and the name is the manifest's hash.
- runs/<id>/record.json          the record, with `sequence` (0 at creation, then one per saved step, the final
  record's the highest) and `final`. Every write is conditional on what the writer last read. Two rules, each on
  its own: a writer whose sequence is not higher than the stored one stops, final or not; and nothing is written
  over a stored final record. So a late step save never overwrites the final record, a stale final record never
  overwrites newer steps, and a final record is never reopened.
- runs/<id>/report.pdf           the report, created exactly once. Whoever finds it there gets the stored bytes.

A write whose answer was lost is settled by reading back, never by writing again without a condition.

Reading has three answers here, never confused: stored (the bytes), absent (S3 says the key does not exist, which it
can say only because the role may list the bucket) and unavailable (refused, failed or timed out: nobody knows). The
fourth answer of the plan, "from before TestRobin kept reports", is the database's to give (a run without its mark).
"""
import hashlib
import json
import os
import uuid

BUCKET_ENV = "EVIDENCE_BUCKET"
MARK = "durable-v1"          # runs.evidence for a run whose evidence is kept here
ATTEMPTS = 4                 # how often one write is tried against other writers before it gives up
ABSENT_CODES = {"NoSuchKey", "404", "NotFound"}
EXISTS_CODES = {"PreconditionFailed", "412"}              # the condition did not hold: for a create, the key exists
CONFLICT_CODES = {"ConditionalRequestConflict", "409"}    # S3 could not decide yet: says nothing of what is stored
SEAL = b'{"complete": true}\n'                             # runs/<id>/complete.json, written after the final record


class Unavailable(Exception):
    """The store could not be asked, or did not give an answer that settles the question. Not absence."""


class Read:
    """One read's answer: state is "stored" (with data and etag), "absent" or "unavailable" (with cause)."""

    def __init__(self, state, data=None, etag=None, cause=None):
        self.state, self.data, self.etag, self.cause = state, data, etag, cause

    def __repr__(self):
        return f"Read({self.state!r}{', ' + self.cause if self.cause else ''})"


def code_of(exc):
    """The service's code for a failed call, or the error's type when there is none (a timeout, a lost connection)."""
    answer = getattr(exc, "response", None)
    code = answer.get("Error", {}).get("Code") if isinstance(answer, dict) else None
    return str(code) if code else type(exc).__name__


def sequence_of(record):
    """A record's sequence: a whole number from 0."""
    sequence = record.get("sequence") if isinstance(record, dict) else None
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise ValueError("a record needs a sequence, a whole number from 0")
    return sequence


def may_replace(stored, new):
    """Whether `new` may be written over `stored`: never over a final record, and only with a higher sequence."""
    return stored.get("final") is not True and sequence_of(new) > sequence_of(stored)


class EvidenceStore:
    def __init__(self, bucket, client):
        if not bucket:
            raise ValueError("the evidence bucket's name is empty")
        self.bucket, self.s3 = bucket, client

    # --- keys ---------------------------------------------------------------------------------------------------
    @staticmethod
    def prefix(run_id):
        """runs/<id>/ for a run id that is a UUID, as every run's is; anything else is refused, so no caller's value
        can name another prefix."""
        if str(uuid.UUID(str(run_id))) != str(run_id).lower():
            raise ValueError("a run id is a UUID in its usual form")
        return f"runs/{str(run_id).lower()}/"

    # --- reading ------------------------------------------------------------------------------------------------
    def _get(self, key):
        try:
            answer = self.s3.get_object(Bucket=self.bucket, Key=key)
            return Read("stored", answer["Body"].read(), answer.get("ETag"))
        except Exception as exc:  # noqa: BLE001 - told apart by the service's code
            code = code_of(exc)
            return Read("absent") if code in ABSENT_CODES else Read("unavailable", cause=code)

    def read_record(self, run_id):
        """The stored record as a Read whose data is the parsed record; a stored value that does not parse is
        unavailable, never absent."""
        read = self._get(self.prefix(run_id) + "record.json")
        if read.state == "stored":
            try:
                read.data = json.loads(read.data)
                sequence_of(read.data)
            except (ValueError, AttributeError, TypeError):
                return Read("unavailable", cause="the stored record does not parse")
        return read

    def read_report(self, run_id):
        return self._get(self.prefix(run_id) + "report.pdf")

    def report_verdict(self, run_id):
        """What the published report says of the run's evidence, without reading the report: "stored" with the
        verdict it was published with (a dict of words; empty for a report published without one), "absent" when
        no report is published, or "unavailable". One byte of the object is asked for; its metadata comes with it."""
        try:
            answer = self.s3.get_object(Bucket=self.bucket, Key=self.prefix(run_id) + "report.pdf", Range="bytes=0-0")
            return Read("stored", dict(answer.get("Metadata") or {}), answer.get("ETag"))
        except Exception as exc:  # noqa: BLE001 - told apart by the service's code
            code = code_of(exc)
            return Read("absent") if code in ABSENT_CODES else Read("unavailable", cause=code)

    def read_image(self, run_id, sha256):
        return self._get(self.prefix(run_id) + f"images/{self._hash(sha256)}.png")

    def read_seal(self, run_id):
        """Whether the run's evidence was sealed complete: stored, absent, or unavailable (nobody knows)."""
        read = self._get(self.prefix(run_id) + "complete.json")
        if read.state == "stored" and read.data != SEAL:
            return Read("unavailable", cause="the stored seal is not a seal")
        return read

    # --- writing ------------------------------------------------------------------------------------------------
    @staticmethod
    def _hash(sha256):
        text = str(sha256).lower()
        if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
            raise ValueError("a picture is named by its SHA-256 in hexadecimal")
        return text

    def _put(self, key, body, content_type, metadata=None, **condition):
        """One conditional PUT. Returns ("written" | "exists" | "unknown", code): exists means the condition did
        not hold (412); unknown is everything else, a conflict S3 asks to retry (409) included, which says nothing
        of what is stored, so the caller reads back."""
        try:
            if metadata:
                condition["Metadata"] = metadata
            self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type, **condition)
            return "written", None
        except Exception as exc:  # noqa: BLE001
            code = code_of(exc)
            return ("exists" if code in EXISTS_CODES else "unknown"), code

    def _create(self, key, body, content_type, same, metadata=None):
        """Create the object once and return the stored bytes: these, or the ones already there. Each round that
        does not end in "written" or "exists" reads back; only an object that is there, and passes `same`, settles
        it, and a key that is still absent is tried again. Unavailable when it cannot be told what is stored."""
        code = cause = None
        for _ in range(ATTEMPTS):
            outcome, code = self._put(key, body, content_type, metadata, IfNoneMatch="*")
            if outcome == "written":
                return body
            read = self._get(key)
            if read.state == "stored" and same(read.data):
                return read.data
            if read.state == "stored":
                raise Unavailable("what is stored under the name is not what the name says")
            cause = read.cause or read.state
            if read.state == "unavailable":
                break
        raise Unavailable(f"it could not be told that the object is stored ({code}; reading back: {cause})")

    def put_image(self, run_id, sha256, data):
        """Store a picture under its hash, once. Raises ValueError when the bytes are not that hash's, and
        Unavailable when it cannot be told that the picture is stored. A key that exists (412) is taken as stored
        without reading back: every writer checks the bytes against the name first. A conflict (409) is not."""
        name = self._hash(sha256)
        if hashlib.sha256(data).hexdigest() != name:
            raise ValueError("the picture's bytes do not have the hash it is named by")
        key = self.prefix(run_id) + f"images/{name}.png"
        outcome, _ = self._put(key, data, "image/png", IfNoneMatch="*")
        if outcome in ("written", "exists"):
            return
        try:
            self._create(key, data, "image/png", lambda stored: hashlib.sha256(stored).hexdigest() == name)
        except Unavailable as exc:
            raise Unavailable(f"the picture could not be stored: {exc}") from None

    def write_record(self, run_id, record):
        """Store the record if it may replace the stored one (may_replace). Returns "written", or "superseded"
        when it may not (the writer stops). Raises Unavailable when neither can be told."""
        sequence_of(record)
        key = self.prefix(run_id) + "record.json"
        body = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        code = None
        for _ in range(ATTEMPTS):
            current = self.read_record(run_id)
            if current.state == "unavailable":
                raise Unavailable(f"the stored record could not be read ({current.cause})")
            if current.state == "stored":
                if current.data == record:
                    return "written"                      # ours, from a write whose answer was lost
                if not may_replace(current.data, record):
                    return "superseded"
                condition = {"IfMatch": current.etag}
            else:
                condition = {"IfNoneMatch": "*"}
            outcome, code = self._put(key, body, "application/json", **condition)
            if outcome == "written":
                return "written"
            # exists: another writer got in between the read and the write; unknown: a conflict, a refusal or a lost
            # answer. Either way the next round reads what is stored now and decides again from that.
        raise Unavailable(f"the record could not be stored after {ATTEMPTS} tries ({code})")

    def publish_report(self, run_id, pdf, verdict=None):
        """Publish the report once and return the canonical bytes: these, or the ones already stored. `verdict`
        (short words: what this report says of the run's evidence) is stored with it, in the same write, as the
        object's metadata, so whoever asks later what the report says need not read or judge anything again
        (report_verdict). Raises Unavailable when it cannot be told which bytes are stored; then nothing may be
        served."""
        try:
            return self._create(self.prefix(run_id) + "report.pdf", pdf, "application/pdf", lambda stored: True, verdict)
        except Unavailable as exc:
            raise Unavailable(f"the report could not be published: {exc}") from None


    def seal(self, run_id):
        """Say, once and for good, that every save of the run was accepted (the worker's rule 8). Raises Unavailable
        when it cannot be told whether the seal is stored; whoever reads the run then finds out from the store."""
        try:
            self._create(self.prefix(run_id) + "complete.json", SEAL, "application/json", lambda stored: stored == SEAL)
        except Unavailable as exc:
            raise Unavailable(f"the seal could not be stored: {exc}") from None


def from_environment(env=None, client=None):
    """The store for this process, or None when EVIDENCE_BUCKET is not set. boto3 is imported only here."""
    env = os.environ if env is None else env
    bucket = env.get(BUCKET_ENV)
    if not bucket:
        return None
    if client is None:
        import boto3
        from botocore.config import Config
        client = boto3.client("s3", config=Config(connect_timeout=3, read_timeout=10,
                                                  retries={"total_max_attempts": 2}))
    return EvidenceStore(bucket, client)
