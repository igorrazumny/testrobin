"""REQ-594 step 6 part 4 (b), b2.1a: how the function that runs the owner reads and writes the lifecycle's state item.
Its contract is the step 6 adapter design, section 3 (v .3).

One item, `app`, holds the owner's state (`owner`, `owner_version`) and the name's journal (`origin_journal`,
`origin_version`) side by side, each one JSON text with its version as a number. This module gives owner.step and
origin_mover.step their load() and save() on it, for ONE step (one call of owner.step), and keeps the section's rules:

- Every read is a fresh, strongly consistent read of the whole item. Both pure modules read back after a write that was
  not answered; from an earlier copy a claim that was kept would read as absent and stay open for ever.
- What a step has read is not what it may act on. The step's FIRST read of the owner is its decision: the epoch, the
  version, the phase, and the target that phase asks of the name. A NEW claim of the name is conditional on that
  version, needs the phase parking or publishing and that phase's target, and is not sent at all once a later read has
  shown another owner version: a later read never becomes its authority.
- A mover write is a new claim, an update of the SAME claim (its receipt; its closing as confirmed, refused or never
  sent; and, once, the refinement of a claim recorded as unanswered by its own request's later answer: accepted with
  its id, or closed as refused), or it is refused here: nothing else is a write the mover makes for the owner. An update of the same claim
  carries the journal's condition alone, so that a receipt can be recorded in every phase.
- The owner's save is conditional on its own version as passed AND on the journal's version: the version the consumed
  evidence carries when the save records a new `name`, else the version the step knows. When the step does not know the
  journal's version (a mover write was not answered) the save is not sent and answers "conflict", with ONE exception:
  a save that differs from the owner's state as last read in `held` alone goes on the owner's version alone.
- "Unknown" is never "absent" and never "unchanged": a write that was not answered makes its version unknown until the
  next read. And no version is never a permission: a `name` without a whole journal version is not saved at all.
- The item is read for an action only as ONE activation: the owner's state with its epoch, the journal, and the
  journal's active marker naming that very epoch. An owner without its marker, a marker without its owner, or two
  epochs, stop the caller that asked. An item with neither is not activated, and reads as that.

It has no client of its own: its caller gives it `ddb` (get_item and update_item as boto3's DynamoDB client has them,
built with exactly one attempt) and `names`, the name's side of the mover's env (listing, send, change_status,
mark_read, new_id, now, zone, name), which b2.1b builds on Route 53 and SSM. The journal must carry the owner's
`active` marker: a journal that the operator's command still owns is never read for a change here.
"""
import json

KEY = {"pk": {"S": "app"}}
OWNER, OWNER_VERSION, JOURNAL, JOURNAL_VERSION = "owner", "owner_version", "origin_journal", "origin_version"
NAMES = {"#o": OWNER, "#ov": OWNER_VERSION, "#j": JOURNAL, "#jv": JOURNAL_VERSION}
TARGET_OF = {"parking": lambda state: ("parked", None), "publishing": lambda state: ("live", state.get("address"))}
CONFLICT = "ConditionalCheckFailedException"


class Unknown:
    """A version this step does not know: a write of it was not answered. Never taken for absent or unchanged."""
    def __repr__(self):
        return "unknown"


UNKNOWN = Unknown()


class Problem(Exception):
    """The item could not be read, or did not read as the two values with their versions; the text says what."""


def code_of(failed):
    """The service's own error code of THIS call when the exception carries one (botocore's ClientError), else its type."""
    response = getattr(failed, "response", None)
    code = ((response or {}).get("Error") or {}).get("Code") if isinstance(response, dict) else None
    return code if isinstance(code, str) and code else type(failed).__name__


def whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def pair_of(item, value, version, what):
    """(version, value) of one of the item's two JSON texts, (None, None) when neither attribute is there."""
    v, j = item.get(version), item.get(value)
    if v is None and j is None:
        return None, None
    try:
        found = int(v["N"]), json.loads(j["S"])
    except (KeyError, TypeError, ValueError):
        found = None
    if not found or found[0] < 1 or not isinstance(found[1], dict):
        raise Problem(f"{what} does not read as a value with its version")
    return found


def kind_of(before, after, keep, never="never sent by its caller"):
    """What a mover write changes in the journal: "claim" (it opens a new, unrecorded change and nothing else), "same"
    (the open claim's receipt, or its closing into the history, with what is published moved only to what that claim
    wanted), or None for everything else. A receipt may refine the same claim once: one recorded as unanswered may
    become accepted with its id, or be closed as refused; an accepted one is never rewritten, and a closing as never
    sent is no refinement. `keep` is the mover's own number of closed changes kept, `never` how its receipts say that
    a request was not launched."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    rest = lambda j: {k: v for k, v in j.items() if k not in ("open", "seq", "done", "published", "rev")}      # noqa: E731
    if rest(before) != rest(after):                    # the hand-over, the owner's id, the active marker: never the mover's here
        return None
    was, now = before.get("open"), after.get("open")
    still = all(before.get(k) == after.get(k) for k in ("done", "published", "rev"))
    if was is None:
        new = isinstance(now, dict) and now.get("outcome") == "dispatching" and now.get("id") is None and isinstance(now.get("claim"), str)
        return "claim" if new and still and after.get("seq") == (before.get("seq") or 0) + 1 else None
    if after.get("seq") != before.get("seq") or was.get("outcome") is None:
        return None
    if isinstance(now, dict):                          # the receipt, written into the very claim that was open
        same = {k: v for k, v in now.items() if k not in ("outcome", "id")} == {k: v for k, v in was.items() if k not in ("outcome", "id")}
        answered = (isinstance(now.get("id"), str) and bool(now["id"])) if now.get("outcome") == "accepted" else (now.get("outcome") == "unanswered" and now.get("id") is None)
        refined = was.get("outcome") == "unanswered" and was.get("id") is None and now.get("outcome") == "accepted"      # its own later answer
        return "same" if same and still and answered and (was.get("outcome") == "dispatching" or refined) else None
    done = after.get("done") or []
    if now is not None or not done or not isinstance(done[-1], dict) or done[:-1] != (before.get("done") or [])[-(keep - 1):]:
        return None
    closed, fixed = done[-1], lambda op: {k: v for k, v in op.items() if k not in ("outcome", "id", "confirmed", "closed")}      # noqa: E731
    if fixed(closed) != fixed(was) or closed.get("id") != was.get("id"):      # the very operation that was open, and its own id
        return None
    outcome, confirmed, want = closed.get("outcome"), closed.get("confirmed"), was.get("want") or {}
    if before.get("published") == after.get("published") and before.get("rev") == after.get("rev"):
        unsent = isinstance(outcome, str) and (outcome == "never_sent" or outcome.startswith("refused: "))      # closed without a confirmation
        late = isinstance(outcome, str) and outcome.startswith("refused: ") and not outcome.startswith(f"refused: {never}")      # Route 53's own later refusal
        return "same" if unsent and confirmed is None and (was.get("outcome") == "dispatching" or (was.get("outcome") == "unanswered" and late)) else None
    proved = (outcome, confirmed) in (("accepted", "insync"), ("unanswered", "servers")) and outcome == was.get("outcome")
    exact = after.get("published") == dict(want, id=was.get("id"), claim=was.get("claim"), confirmed=confirmed) and after.get("rev") == want.get("rev")
    return "same" if proved and exact and isinstance(was.get("claim"), str) else None


class Step:
    """What ONE call of owner.step reads, knows and may act on. Make a new one for every call."""

    def __init__(self, ddb, table, names, owner, mover):
        self.ddb, self.table, self.names, self.owner, self.mover = ddb, table, names, owner, mover
        self.decision = None             # {"version", "epoch", "phase", "target"}: the step's FIRST read of the owner
        self.state = None                # the owner's state as last read, or as this step last wrote it
        self.expected = None             # the owner versions that are this step's own: read, or written by it
        self.moved = False               # a later read showed another owner version: the owner moved on under this step
        self.journal = UNKNOWN           # (version, journal) as last read or written by this step
        self.deploy = None               # the deploy's record on the item, as last read (b2.1b's snapshot asks it)

    # --- the one read -------------------------------------------------------------------------------------------
    def read(self):
        try:
            item = self.ddb.get_item(TableName=self.table, Key=KEY, ConsistentRead=True).get("Item") or {}
        except Exception as failed:  # noqa: BLE001 - whatever the client raised: nothing was read
            raise Problem(f"the lifecycle's state item could not be read ({code_of(failed)})") from None
        if not isinstance(item, dict):
            raise Problem("the lifecycle's state item did not read as an item")
        owner = pair_of(item, OWNER, OWNER_VERSION, "the owner's state")
        journal = pair_of(item, JOURNAL, JOURNAL_VERSION, "the name's journal")
        record = item.get("deploy")
        try:
            self.deploy = json.loads(record["S"]) if record is not None else None
        except (KeyError, TypeError, ValueError):
            raise Problem("the deploy's record on the item does not read as one") from None
        marker, epoch = (journal[1] or {}).get("active"), (owner[1] or {}).get("epoch")
        if owner[1] is not None or marker is not None:    # activated: both values, and a marker that names the owner's own epoch
            named = isinstance(marker, dict) and isinstance(marker.get("epoch"), str) and bool(marker["epoch"])
            if owner[1] is None or journal[1] is None or not named or marker["epoch"] != epoch:
                raise Problem("the owner's state and the journal's active marker do not name one activation; nothing is read for an action")
        if self.expected is not None and owner[0] not in self.expected:
            self.moved = True                           # not this step's own version: an observation, never an authority
        elif self.expected is not None:
            self.expected = {owner[0]}
        self.state, self.journal = owner[1], journal
        return owner, journal

    def update(self, values, expression, condition, names):
        """One conditional update: "ok" | "conflict" | "unknown" (it may have been applied)."""
        try:
            self.ddb.update_item(TableName=self.table, Key=KEY, UpdateExpression=expression, ConditionExpression=condition,
                                 ExpressionAttributeNames={k: NAMES[k] for k in names}, ExpressionAttributeValues=values, ReturnValues="NONE")
        except Exception as failed:  # noqa: BLE001 - only the service's own failed condition says "not applied"
            return "conflict" if code_of(failed) == CONFLICT else "unknown"
        return "ok"

    # --- the owner's side -------------------------------------------------------------------------------------
    def owner_load(self):
        try:
            (version, state), _ = self.read()
        except Problem as failed:
            raise self.owner.Unreadable(str(failed)) from None
        if self.decision is None and state is not None:
            aim = TARGET_OF.get(state.get("phase"))
            self.decision = {"version": version, "epoch": state.get("epoch"), "phase": state.get("phase"), "target": aim(state) if aim else None}
            self.expected = {version}
        return version, state

    def owner_save(self, version, state):
        if self.decision is None or not whole(version) or self.expected is None or version not in self.expected:
            return "conflict"                           # not a version this step read or wrote: nothing is sent
        fresh = isinstance(state.get("name"), dict) and state.get("name") != (self.state or {}).get("name")
        if fresh or self.journal is not UNKNOWN:        # a consumed done names the journal version of its own evidence
            paired = state["name"].get("version") if fresh else self.journal[0]
            if not whole(paired) or paired < 1:         # no version is never a permission: nothing is sent
                return "conflict"
        else:                                           # the journal's version is not known: only the receipt may be kept
            bare = lambda s: {k: v for k, v in (s or {}).items() if k != "held"}      # noqa: E731
            if self.state is None or bare(state) != bare(self.state) or state.get("held") == self.state.get("held"):
                return "conflict"
            paired = None                               # the ONE save that goes on the owner's version alone
        values = {":o": {"S": json.dumps(state, sort_keys=True)}, ":n": {"N": str(version + 1)}, ":v": {"N": str(version)}}
        condition, names = "#ov = :v", ["#o", "#ov"]
        if paired is not None:
            values[":j"], condition, names = {"N": str(paired)}, "#ov = :v AND #jv = :j", ["#o", "#ov", "#jv"]
        saved = self.update(values, "SET #o = :o, #ov = :n", condition, names)
        if saved == "ok":
            self.state, self.expected = json.loads(json.dumps(state)), {version + 1}
        elif saved == "unknown":
            self.expected = {version, version + 1}      # either may be there at the next read, and both are this step's
        return saved

    # --- the mover's side ---------------------------------------------------------------------------------------
    def mover_env(self):
        return MoverEnv(self)

    def mover_load(self):
        try:
            _, (version, journal) = self.read()
        except Problem as failed:
            raise self.mover.Unreadable(str(failed)) from None
        if journal is None or not journal.get("active"):
            raise self.mover.Unreadable("the name's journal does not carry the owner's active marker: the operator's command owns it; nothing is changed")
        return version, journal

    def mover_save(self, version, journal):
        if self.journal is UNKNOWN or self.journal[0] != version or not whole(version):
            return "conflict"                           # not the journal this step last read or wrote
        kind = kind_of(self.journal[1], journal, self.mover.KEEP, self.mover.NEVER_SENT)
        if kind is None:
            return "conflict"                           # not a write the mover makes for the owner: nothing is sent
        values = {":j": {"S": json.dumps(journal, sort_keys=True)}, ":n": {"N": str(version + 1)}, ":v": {"N": str(version)}}
        condition, names = "#jv = :v", ["#j", "#jv"]
        if kind == "claim":
            d, want = self.decision, journal["open"].get("want") or {}
            target = (want.get("mode"), want.get("address"))
            if d is None or self.moved or d["phase"] not in TARGET_OF or d["target"] != target or self.expected != {d["version"]}:
                return "conflict"                       # an old decision, or none: the claim is not sent
            values[":ov"], condition, names = {"N": str(d["version"])}, "#jv = :v AND #ov = :ov", ["#j", "#jv", "#ov"]
        saved = self.update(values, "SET #j = :j, #jv = :n", condition, names)
        if saved == "ok":
            self.journal = (version + 1, json.loads(json.dumps(journal)))
        elif saved == "unknown":
            self.journal = UNKNOWN
        return saved


class MoverEnv:
    """origin_mover.step's env for one step of the owner: the journal through the step's rules, the name through `names`.
    The insync rule never asks the name servers, and the hand-over was made by the operator's command."""

    def __init__(self, step):
        self.step, self.zone, self.name = step, step.names.zone, step.names.name

    def load(self):
        return self.step.mover_load()

    def save(self, version, journal):
        return self.step.mover_save(version, journal)

    def servers(self):
        raise self.step.mover.Unreadable("the lifecycle function does not ask the name servers (the insync rule)")

    def mark_create(self, value):
        raise self.step.mover.Unreadable("the hand-over is the operator's command's; the lifecycle function never makes its mark")

    def __getattr__(self, name):
        if name in ("listing", "send", "change_status", "mark_read", "new_id", "now"):
            return getattr(self.step.names, name)
        raise AttributeError(name)
