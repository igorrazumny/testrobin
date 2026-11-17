"""REQ-481: where a finished run's evidence is kept, so it survives deploys, restarts and Spot replacements.

Plan: revision 5, section 2 items 3 and 6. One S3 bucket (EVIDENCE_BUCKET,
made by deploy/aws/setup-evidence.sh), reached with the task's own role. This module only stores and reads; when it
is called, and for which runs (never a demo visitor's, REQ-612), is decided by its callers.

Objects of one run, written so that no reader can mix revisions:
- runs/<id>/images/<sha256>.png  a picture under the hash of its own bytes, created once. It can never change
  under its name, and the name is the manifest's hash.
- runs/<id>/record.json          the record, with `sequence` (0 at creation, then one per saved step) and `final`.
  Every write is conditional on what the writer last read. A writer whose record is not newer than the stored one
  stops, so a late step save can never overwrite the final record, and a final record is never reopened.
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
RACE_CODES = {"PreconditionFailed", "412", "ConditionalRequestConflict", "409"}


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


def order_of(record):
    """What makes one record newer than another: final beats everything, then the sequence."""
    sequence = record.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise ValueError("a record needs a sequence, a whole number from 0")
    return (1 if record.get("final") is True else 0, sequence)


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
                order_of(read.data)
            except (ValueError, AttributeError, TypeError):
                return Read("unavailable", cause="the stored record does not parse")
        return read

    def read_report(self, run_id):
        return self._get(self.prefix(run_id) + "report.pdf")

    def read_image(self, run_id, sha256):
        return self._get(self.prefix(run_id) + f"images/{self._hash(sha256)}.png")

    # --- writing ------------------------------------------------------------------------------------------------
    @staticmethod
    def _hash(sha256):
        text = str(sha256).lower()
        if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
            raise ValueError("a picture is named by its SHA-256 in hexadecimal")
        return text

    def _put(self, key, body, content_type, **condition):
        """One conditional PUT. Returns "written", "race" (the condition did not hold: someone else wrote) or
        "unknown" (no answer that settles it; the caller reads back)."""
        try:
            self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type, **condition)
            return "written", None
        except Exception as exc:  # noqa: BLE001
            code = code_of(exc)
            return ("race" if code in RACE_CODES else "unknown"), code

    def put_image(self, run_id, sha256, data):
        """Store a picture under its hash, once. Raises ValueError when the bytes are not that hash's, and
        Unavailable when it cannot be told that the picture is stored."""
        name = self._hash(sha256)
        if hashlib.sha256(data).hexdigest() != name:
            raise ValueError("the picture's bytes do not have the hash it is named by")
        key = self.prefix(run_id) + f"images/{name}.png"
        outcome, code = self._put(key, data, "image/png", IfNoneMatch="*")
        if outcome in ("written", "race"):   # race: it is already there, and under this name it can only be these bytes
            return
        read = self._get(key)                # the answer was lost: read back
        if read.state == "stored" and hashlib.sha256(read.data).hexdigest() == name:
            return
        raise Unavailable(f"the picture could not be stored ({code})")

    def write_record(self, run_id, record):
        """Store the record if it is newer than the stored one. Returns "written", or "superseded" when the stored
        record is as new or newer (the writer stops). Raises Unavailable when neither can be told."""
        mine = order_of(record)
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
                if order_of(current.data) >= mine:
                    return "superseded"
                condition = {"IfMatch": current.etag}
            else:
                condition = {"IfNoneMatch": "*"}
            outcome, code = self._put(key, body, "application/json", **condition)
            if outcome == "written":
                return "written"
            # race: another writer got in between the read and the write; unknown: the answer was lost.
            # Either way the next round reads what is stored now and decides again.
        raise Unavailable(f"the record could not be stored after {ATTEMPTS} tries ({code})")

    def publish_report(self, run_id, pdf):
        """Publish the report once and return the canonical bytes: these, or the ones already stored. Raises
        Unavailable when it cannot be told which bytes are stored; then nothing may be served."""
        key = self.prefix(run_id) + "report.pdf"
        outcome, code = self._put(key, pdf, "application/pdf", IfNoneMatch="*")
        if outcome == "written":
            return pdf
        read = self._get(key)   # already there, or the answer was lost: what is stored is the report
        if read.state == "stored":
            return read.data
        raise Unavailable(f"the report could not be published ({code}; reading back: {read.cause or read.state})")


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
