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
  to the same text. Any other value in a picture's field stays in the record as it is. The two never look alike in
  what is stored: a picture's field is always {"picture": {"sha256", "head"}} or {"value": whatever it held}, so a
  value that happens to be a dictionary is never read as a reference.
- What from_stored returns is a record the app can use, or it raises ValueError: the stored record must carry every
  attribute a new EvidenceRecord has (taken from the class itself, so it follows the code), and every reference
  must have its shape. It never fills a gap from __init__'s defaults.
- What to_stored returns shares nothing with the record it was made from: it is the JSON reading of what will be
  stored, so a later change to the record in memory cannot reach a save already handed over.
- A picture whose bytes cannot be loaded leaves its field empty, and from_stored names it in what it returns, so the
  reader can say the evidence is incomplete instead of showing a record that looks whole (clause 7).
- A value that JSON cannot carry is refused with ValueError, never stored as something else.
- Typed text: the record keeps none in its recorded actions (REQ-573 clause 7, backend/evidence.py). It does keep
  the script as run, each step's value and the closing call's arguments, and so does what is stored: this module
  removes nothing and adds no other copy. A wider redaction would be a decision of its own.
"""
import base64
import binascii
import hashlib
import json

from backend.evidence import EvidenceRecord, StepEvidence

SCHEMA = 1
PICTURES = ("before_screenshot", "after_screenshot", "marker_screenshot")
# What every record of this code carries: the attributes a new one has, apart from its steps.
REQUIRED = frozenset(vars(EvidenceRecord("", "", ""))) - {"steps"}


def admissible(name):
    """Whether `name` may be an attribute of a record's data: an ordinary identifier that is not private or internal
    (no leading underscore) and is not a name of the class itself, such as a method. Checked when a record is stored
    and when it is read, so nothing accepted for storage is refused later, and nothing stored can replace a method
    or the instance's own dictionary."""
    return (isinstance(name, str) and name.isidentifier() and not name.startswith("_")
            and name != "steps" and not hasattr(EvidenceRecord, name))




def _picture_out(value, images):
    """A picture's field as stored: {"picture": {...}} naming its bytes when the data URL survives the round trip
    exactly, otherwise {"value": the field as it is}."""
    kept = {"value": value}
    if not isinstance(value, str) or not value.startswith("data:") or ";base64," not in value:
        return kept
    head, _, encoded = value.partition(";base64,")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return kept
    if base64.b64encode(data).decode("ascii") != encoded or not data:
        return kept
    name = hashlib.sha256(data).hexdigest()
    images[name] = data
    return {"picture": {"sha256": name, "head": head}}


def _picture_in(stored, step_number, field, load, missing):
    """A picture's field back from its stored form; ValueError when it has neither of the two shapes."""
    if isinstance(stored, dict) and set(stored) == {"value"}:
        return stored["value"]
    ref = stored.get("picture") if isinstance(stored, dict) and set(stored) == {"picture"} else None
    if (not isinstance(ref, dict) or set(ref) != {"sha256", "head"} or not isinstance(ref["head"], str)
            or not isinstance(ref["sha256"], str) or len(ref["sha256"]) != 64
            or any(c not in "0123456789abcdef" for c in ref["sha256"])):
        raise ValueError("a stored picture field that is neither a value nor a reference")
    data = load(ref["sha256"])
    if data is None or hashlib.sha256(data).hexdigest() != ref["sha256"]:
        missing.append({"step": step_number, "field": field, "picture": ref["sha256"]})
        return None
    return ref["head"] + ";base64," + base64.b64encode(data).decode("ascii")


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
    fields = {name: value for name, value in vars(record).items() if name != "steps"}
    if not all(admissible(name) for name in fields):
        raise ValueError("the record carries an attribute whose name cannot be stored")
    stored = {"schema": SCHEMA, "durable": True, "sequence": sequence, "final": bool(final), "record": fields,
              "steps": steps}
    try:
        text = json.dumps(stored, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"the record holds a value that cannot be stored ({type(exc).__name__})") from None
    detached = json.loads(text)
    if detached != stored:   # for example a key that is not text, which JSON would turn into text
        raise ValueError("the record holds a value that would not come back as it went in")
    return detached, images


def from_stored(stored, load):
    """(EvidenceRecord, [what could not be loaded]) from a stored record. `load(sha256)` gives a picture's bytes,
    or None when they are not available; such a picture's field is left empty and named as
    {"step": n, "field": name, "picture": sha256}. ValueError for a record of another schema or shape."""
    if not isinstance(stored, dict) or stored.get("schema") != SCHEMA:
        raise ValueError("not a stored evidence record of this schema")
    if not isinstance(stored.get("record"), dict) or not isinstance(stored.get("steps"), list):
        raise ValueError("a stored evidence record without its record or its steps")
    absent = sorted(REQUIRED - set(stored["record"]))
    if absent:
        raise ValueError("a stored evidence record without what every record carries: " + ", ".join(absent))
    if not all(admissible(name) for name in stored["record"]):   # before anything is set on the record
        raise ValueError("a stored evidence record with a name that is no data attribute's")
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
            if name in PICTURES:
                value = _picture_in(value, fields["step_number"], name, load, missing)
            setattr(step, name, value)
        record.steps.append(step)
    return record, missing
