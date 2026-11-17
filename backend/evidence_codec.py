"""REQ-481: an evidence record as it is stored, and back, without loss.

Plan: revision 5, section 2 items 3 and 4. backend/evidence.py's
EvidenceRecord lives in memory with its pictures inside it as data URLs. Stored, the record is JSON and each picture
is its own object under the SHA-256 of its bytes (backend/evidence_store.py), so the record names a picture by that
hash. This module only converts; it stores nothing and decides nothing.

to_stored(record, sequence, final) gives the JSON-ready record and the pictures to store. from_stored(stored, load)
rebuilds the record, asking `load` for each picture's bytes. What comes back equals what went in, field for field:
every attribute the record and its steps carry, the narrative and its state, the capture times, the hashes the
record computed itself, the criteria and the execution configuration. Nothing is added, dropped or recomputed.

- A picture is stored apart only when that loses nothing: its data URL is a base64 one that decodes and encodes back
  to the same text. Any other value in a picture's field stays in the record as it is.
- A picture whose bytes cannot be loaded leaves its field empty, and from_stored names it in what it returns, so the
  reader can say the evidence is incomplete instead of showing a record that looks whole (clause 7).
- A value that JSON cannot carry is refused with ValueError, never stored as something else.
- Typed text: the record already keeps none in its actions (REQ-573 clause 7, backend/evidence.py); this module
  stores the record as it is and adds no other copy.
"""
import base64
import binascii
import hashlib
import json

from backend.evidence import EvidenceRecord, StepEvidence

SCHEMA = 1
PICTURES = ("before_screenshot", "after_screenshot", "marker_screenshot")


def _picture_out(value, images):
    """A picture's field as stored: a reference to its bytes when the data URL survives the round trip exactly,
    otherwise the value itself."""
    if not isinstance(value, str) or not value.startswith("data:") or ";base64," not in value:
        return value
    head, _, encoded = value.partition(";base64,")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return value
    if base64.b64encode(data).decode("ascii") != encoded or not data:
        return value
    name = hashlib.sha256(data).hexdigest()
    images[name] = data
    return {"picture": name, "head": head}


def to_stored(record, sequence, final=False):
    """(stored record, {sha256: bytes}) for one EvidenceRecord. `sequence` and `final` are the store's ordering
    (backend/evidence_store.py); the record's own fields are under "record" and "steps", as they are."""
    images = {}
    steps = []
    for step in record.steps:
        fields = {name: getattr(step, name) for name in StepEvidence.__slots__}
        for name in PICTURES:
            fields[name] = _picture_out(fields[name], images)
        steps.append(fields)
    stored = {"schema": SCHEMA, "durable": True, "sequence": sequence, "final": bool(final),
              "record": {name: value for name, value in vars(record).items() if name != "steps"}, "steps": steps}
    try:
        text = json.dumps(stored, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"the record holds a value that cannot be stored ({type(exc).__name__})") from None
    if json.loads(text) != stored:   # for example a key that is not text, which JSON would turn into text
        raise ValueError("the record holds a value that would not come back as it went in")
    return stored, images


def from_stored(stored, load):
    """(EvidenceRecord, [what could not be loaded]) from a stored record. `load(sha256)` gives a picture's bytes,
    or None when they are not available; such a picture's field is left empty and named as
    {"step": n, "field": name, "picture": sha256}. ValueError for a record of another schema or shape."""
    if not isinstance(stored, dict) or stored.get("schema") != SCHEMA:
        raise ValueError("not a stored evidence record of this schema")
    if not isinstance(stored.get("record"), dict) or not isinstance(stored.get("steps"), list):
        raise ValueError("a stored evidence record without its record or its steps")
    record = EvidenceRecord.__new__(EvidenceRecord)   # every attribute comes from the stored record, none from __init__
    for name, value in stored["record"].items():
        setattr(record, name, value)
    record.steps = []
    missing = []
    for fields in stored["steps"]:
        if not isinstance(fields, dict) or set(fields) != set(StepEvidence.__slots__):
            raise ValueError("a stored step that does not have a step's fields")
        step = StepEvidence.__new__(StepEvidence)
        for name in StepEvidence.__slots__:
            value = fields[name]
            if name in PICTURES and isinstance(value, dict):
                data = load(value["picture"])
                if data is None or hashlib.sha256(data).hexdigest() != value["picture"]:
                    missing.append({"step": fields["step_number"], "field": name, "picture": value["picture"]})
                    value = None
                else:
                    value = value["head"] + ";base64," + base64.b64encode(data).decode("ascii")
            setattr(step, name, value)
        record.steps.append(step)
    return record, missing
