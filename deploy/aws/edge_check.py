"""REQ-594 clause 6, step 6 part 3 (the step 6 plan, section 3): the controlled check's
change to the production distribution, and its removal.

make edge-check ARGS=--add gives the distribution of app.testrobin.ai ONE more origin (the origin name on 8443) and ONE
more behaviour, for the exact path /assets/icon-32.png, so that this one inert file is fetched from the app's task
directly while everything else keeps going through the load balancer. ARGS=--remove takes exactly those two away again.
ARGS=--status reads. The measuring itself is its own command (the next change).

The path: a fixed image the dashboard's page header and tab show. It is public, read-only and carries nothing of a
user. /health is NOT used: the dashboard asks it before its login gate, and a parked /health would leave a fresh page
stuck. While the name is parked during the check, that icon can fail
to load; nothing else changes for a user.

The rules it keeps:
- The distribution's status, ETag and configuration are read as one answer (get-distribution). A change is the
  configuration as read, with only the two entries added or removed, sent once with that ETag (If-Match): a
  configuration changed by anybody since is refused by CloudFront, never overwritten.
- The two entries are made from what is there: the new origin is the load balancer's origin as read (so it carries the
  same origin header, timeouts and whatever fields AWS adds), with its own id, the origin name, port 8443, one
  connection attempt and a 2 s connection timeout; the behaviour is the default behaviour as read, for that one path,
  GET and HEAD only. Existing behaviours keep their order; the new one goes last.
- The origin header's value is a secret. It is never printed, never an argument of a command and never in the record:
  the configuration goes to the aws command as a file only this user can read, in a folder of its own that is removed,
  and the record keeps a fingerprint of the two entries, not the entries.
- Every request is written to the record before it goes out (one attempt each). The requests sent against one ETag
  form one open group. The group is closed only when none of them can still apply: the distribution has another ETag
  (no If-Match of the group can match any more), or CloudFront itself refused every one of them. One request's refusal
  says nothing about another request of the group. While the group is open, the same command can be run again: its
  request joins the group against the same ETag, and CloudFront applies at most one change against one ETag. The one
  case that only waits: the wanted state is already what is read (nothing to send) while a request of the group can
  still apply. What a closed group's record says is what was read, not which request did it. "Done" needs the wanted
  state in the very reading that says Deployed.
- An origin at the origin name that is not this check's stops --add and --remove alike; it is never removed here.
- --add needs the distribution to hold exactly what setup-edge.py manages, the origin name live in the mover's journal
  with no open change, and no trace of this check. --remove needs none of that: it removes its own two entries, exactly
  as recorded, from whatever the configuration is now, and refuses only when those entries were altered or something
  else uses the test origin.
- --status reads and writes nothing.
While the two entries are there, make setup-edge's build refuses (the distribution holds what it does not manage).
Standard library only; it calls the aws command, for which the tests put a stand-in.
"""
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


origin_ = _load("origin_command", HERE / "origin.py")           # the mover's world, for the journal's reading
aws_, Refused = origin_.aws_, origin_.Refused
DOMAIN, ORIGIN_NAME = "app.testrobin.ai", "origin.app.testrobin.ai"
ALB_ID, CHECK_ID, PATH, PORT = "testrobin-alb", "testrobin-origin-check", "/assets/icon-32.png", 8443
STATE = Path.home() / ".testrobin" / "edge-check.json"
EDGE_LOCK = Path.home() / ".testrobin" / "edge_routes" / ".executor.lock"   # the edge tool's: one executor per machine
LOCK = {"fd": None}
REFUSED = ("PreconditionFailed", "InvalidIfMatchVersion", "AccessDenied", "MalformedInput", "InvalidArgument", "IllegalUpdate",
           "NoSuchDistribution", "NoSuchOrigin", "TooManyOrigins", "TooManyCacheBehaviors")
DEPLOY_SECONDS, PAUSE = 900.0, 15.0
USAGE = "usage: edge_check.py --add | --remove | --status   (make edge-check ARGS=...)"


def say(text):
    print(text, flush=True)


def find():
    """The id of the one distribution that carries app.testrobin.ai, from one whole listing."""
    listing = aws_.asked("the distributions", "cloudfront", "list-distributions", "--no-paginate").get("DistributionList")
    items = listing.get("Items", []) if isinstance(listing, dict) else None
    if not isinstance(items, list) or listing.get("IsTruncated") is not False:
        raise Refused("the listing of distributions is not whole")
    ours = [d for d in items if isinstance(d, dict) and DOMAIN in ((d.get("Aliases") or {}).get("Items") or [])]
    if len(ours) != 1 or not isinstance(ours[0].get("Id"), str):
        raise Refused(f"{len(ours)} distributions carry {DOMAIN}, not exactly one")
    return ours[0]["Id"]


def read(distribution):
    """(status, ETag, configuration) of the distribution, from one answer."""
    answer = aws_.asked("the distribution", "cloudfront", "get-distribution", "--id", distribution)
    try:
        one, etag = answer["Distribution"], answer["ETag"]
        status, config = one["Status"], one["DistributionConfig"]
        if one["Id"] != distribution or not all(isinstance(v, str) and v for v in (status, etag)) or DOMAIN not in config["Aliases"]["Items"]:
            raise ValueError
        for part in ("Origins", "CacheBehaviors"):
            if config[part]["Quantity"] != len(config[part].get("Items") or []):
                raise ValueError
    except (KeyError, TypeError, ValueError):
        raise Refused("the distribution did not read as one distribution of app.testrobin.ai with its status, ETag and configuration") from None
    return status, etag, config


def entries(config):
    """(origin, behaviour) this check adds, made from the configuration as read."""
    albs = [o for o in config["Origins"]["Items"] if o.get("Id") == ALB_ID]
    if len(albs) != 1 or not (albs[0].get("CustomHeaders") or {}).get("Items") or "CustomOriginConfig" not in albs[0]:
        raise Refused("the load balancer's origin did not read as one origin with its origin header")
    origin = copy.deepcopy(albs[0])
    origin.update(Id=CHECK_ID, DomainName=ORIGIN_NAME, ConnectionAttempts=1, ConnectionTimeout=2)
    origin["CustomOriginConfig"]["HTTPSPort"] = PORT
    behaviour = copy.deepcopy(config["DefaultCacheBehavior"])
    behaviour.update(PathPattern=PATH, TargetOriginId=CHECK_ID)
    behaviour["AllowedMethods"] = {"Quantity": 2, "Items": ["HEAD", "GET"], "CachedMethods": {"Quantity": 2, "Items": ["HEAD", "GET"]}}
    return origin, behaviour


def fingerprint(origin, behaviour):
    """A hash of the pair. CloudFront gives a behaviour's two method lists back in an order of its own, so those two
    lists are taken as sets with their counts; everything else, the order of all other lists included, is taken as it is."""
    behaviour = copy.deepcopy(behaviour)
    methods = behaviour.get("AllowedMethods")
    if isinstance(methods, dict):
        for part in (methods, methods.get("CachedMethods")):
            if isinstance(part, dict) and isinstance(part.get("Items"), list):
                part["Items"] = sorted(map(str, part["Items"]))
    return hashlib.sha256(json.dumps([origin, behaviour], sort_keys=True).encode()).hexdigest()


def found(config):
    """(origin, behaviour) with this check's id and path in the configuration, each or None; and every other user of
    the test origin (a behaviour, the default, an origin group)."""
    origins = [o for o in config["Origins"]["Items"] if o.get("Id") == CHECK_ID or str(o.get("DomainName", "")).rstrip(".").lower() == ORIGIN_NAME]
    behaviours = [b for b in config["CacheBehaviors"].get("Items") or [] if b.get("PathPattern") == PATH]
    others = [b.get("PathPattern") for b in config["CacheBehaviors"].get("Items") or [] if b.get("TargetOriginId") == CHECK_ID and b.get("PathPattern") != PATH]
    if config["DefaultCacheBehavior"].get("TargetOriginId") == CHECK_ID:
        others.append("the default behaviour")
    if CHECK_ID in json.dumps(config.get("OriginGroups") or {}):
        others.append("an origin group")
    if len(origins) > 1 or len(behaviours) > 1:
        raise Refused("the distribution holds more than one origin at the origin name or more than one behaviour for the check's path")
    return (origins[0] if origins else None), (behaviours[0] if behaviours else None), others


def with_entries(config, origin, behaviour):
    new = copy.deepcopy(config)
    new["Origins"]["Items"] = new["Origins"]["Items"] + [origin]
    new["Origins"]["Quantity"] = len(new["Origins"]["Items"])
    new["CacheBehaviors"]["Items"] = (new["CacheBehaviors"].get("Items") or []) + [behaviour]
    new["CacheBehaviors"]["Quantity"] = len(new["CacheBehaviors"]["Items"])
    return new


def without_entries(config):
    new = copy.deepcopy(config)
    new["Origins"]["Items"] = [o for o in new["Origins"]["Items"] if o.get("Id") != CHECK_ID]
    new["Origins"]["Quantity"] = len(new["Origins"]["Items"])
    kept = [b for b in new["CacheBehaviors"].get("Items") or [] if b.get("PathPattern") != PATH]
    new["CacheBehaviors"] = {"Quantity": len(kept), **({"Items": kept} if kept else {})}
    return new


def managed(config):
    """Whether setup-edge.py says the configuration holds only what it manages. The file is this user's alone."""
    folder = tempfile.mkdtemp(prefix="edge-check-")
    try:
        os.chmod(folder, 0o700)
        path = Path(folder) / "config.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(config))
        r = subprocess.run([sys.executable, "-I", str(HERE / "setup-edge.py"), "managed", str(path)], capture_output=True, text=True, timeout=60)
        return r.returncode == 0, (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def update(distribution, etag, config):
    """One update with If-Match, as exactly one request: ("accepted", new ETag) | ("refused", code) | ("unknown", why).
    The configuration reaches the aws command as a file only this user can read; nothing of it is printed."""
    folder = tempfile.mkdtemp(prefix="edge-check-")
    try:
        os.chmod(folder, 0o700)
        path = Path(folder) / "config.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(config))
        return send(distribution, etag, path)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def send(distribution, etag, path):
    """One update with If-Match from the configuration stored in `path`, as exactly one request (the CLI's retries
    off): ("accepted", new ETag) | ("refused", code) | ("unknown", why). The file is sent as it is: the edge tool's
    stored artifact goes through here unchanged (REQ-594 part 5, the edge tool's design, section 5)."""
    rc, out, err = origin_.once("cloudfront", "update-distribution", "--id", distribution, "--if-match", etag,
                                "--distribution-config", f"file://{path}", "--query", "ETag")
    if rc == 0:
        try:
            new = json.loads(out)
        except ValueError:
            new = None
        return ("accepted", new) if isinstance(new, str) and new and new != etag else ("unknown", "an answer without a new ETag")
    code = aws_.code_of(err, "UpdateDistribution")
    return ("refused", code) if code in REFUSED else ("unknown", code or "no answer that names a code")


def load():
    try:
        state = json.loads(STATE.read_text())
    except FileNotFoundError:
        return {"open": None, "added": None, "done": []}
    except (OSError, ValueError):
        raise Refused(f"the check's record {STATE} cannot be read; nothing was changed") from None
    if not isinstance(state, dict) or set(state) != {"open", "added", "done"}:
        raise Refused(f"the check's record {STATE} is not this command's; nothing was changed")
    return state


def save(state):
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    part = STATE.with_suffix(f".{os.getpid()}.part")
    part.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    os.replace(part, STATE)


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def holds(config, state):
    """'added' when the configuration holds exactly the recorded pair and nothing else uses the test origin; 'none' when
    it holds nothing of the check; otherwise Refused with what is there (paths and ids, never a value)."""
    origin, behaviour, others = found(config)
    if origin is None and behaviour is None and not others:
        return "none"
    if origin is None or behaviour is None or others:
        raise Refused("the distribution holds part of the check or another user of its origin: "
                      + ", ".join(["no test origin"] * (origin is None) + ["no behaviour for the path"] * (behaviour is None) + [str(o) for o in others]))
    known = [(state.get("added") or {}).get("fingerprint")] + [a["fingerprint"] for a in (state.get("open") or {}).get("attempts") or []]
    if fingerprint(origin, behaviour) not in [k for k in known if k]:
        raise Refused("the distribution holds an origin and a behaviour for the check that are not the ones this command recorded "
                      "(altered, or made elsewhere); nothing is removed or overwritten")
    return "added"


def settle(distribution, state):
    """Look at the open group of attempts. Every attempt in it was sent against the group's one ETag. Returns (status,
    ETag, configuration, unresolved) as read now. The group is closed only when no attempt in it can still apply: the
    distribution has another ETag than the group's (no If-Match of the group can match any more), or CloudFront itself
    refused every single attempt. One attempt's refusal says nothing about another attempt;
    while the ETag is the group's and any attempt is not refused, the group is unresolved."""
    status, etag, config = read(distribution)
    group = state["open"]
    if group is None:
        return status, etag, config, False
    if etag == group["etag"]:
        if not all(a["outcome"] == "refused" for a in group["attempts"]):
            return status, etag, config, True
        result = "every attempt was refused by CloudFront; the version did not move"
    else:
        try:
            here = holds(config, state)
        except Refused:
            here = "something else"
        result = f"the version moved from {group['etag']} to {etag}; what is read now: {here}"
        if here in ("added", "none"):
            state["added"] = ({"fingerprint": group["attempts"][-1]["fingerprint"], "at": group["attempts"][-1]["at"]}
                              if here == "added" else None)
    state.update(open=None, done=state["done"][-9:] + [dict(group, closed=now(), result=result)])
    save(state)
    say(f"the open change against ETag {group['etag']} ({len(group['attempts'])} attempt(s)) is closed: {result}")
    return status, etag, config, False


def deployed(distribution):
    end = time.monotonic() + DEPLOY_SECONDS
    while True:
        status, etag, config = read(distribution)
        if status == "Deployed":
            return etag, config
        if time.monotonic() >= end:
            raise Refused(f"the distribution is {status}, not Deployed, after {DEPLOY_SECONDS:.0f} s; nothing is wrong by that alone: run --status")
        time.sleep(PAUSE)


UNRESOLVED = ("UNRESOLVED: a change was sent against ETag {etag} and its outcome is not known; the distribution still has that ETag, so "
              "the request can still apply. ")


def edge_lock():
    """This machine's one edge lock (REQ-594 part 5, the edge tool's contract v .4, section 2), kept by this process until
    its command ends; every helper of the edge tool it runs gets it as that helper's fd 9, as setup-edge.sh's do."""
    EDGE_LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(EDGE_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Refused("another edge operation runs on this machine (its lock is held); nothing was changed") from None
    LOCK["fd"] = fd


class Held:
    """The edge tool's held forms (deploy/aws/edge_commands.py) under this process's edge lock: edge#route held for
    edge-check for the whole command, and its update sent as an attempt of that record (a stored, authorized request)."""

    def run(self, *args):
        fd = LOCK["fd"]                                # the child's fd 9 is this lock, as setup-edge.sh's helpers have it
        r = subprocess.run(["bash", "-c", 'exec 9>&"$0" && exec python3 -I "$@"', str(fd), str(HERE / "edge_commands.py"), *args],
                           capture_output=True, text=True, pass_fds=(fd,))
        for line in r.stderr.splitlines():
            say(line)
        return r.returncode, r.stdout.split()

    def hold(self):
        rc, out = self.run("--hold", "edge-check")
        if rc != 0 or len(out) != 1:
            raise Refused("edge#route could not be held for edge-check (see above); nothing was changed")
        return out[0]

    def update(self, ident, distribution, etag, config):
        """("accepted" | "refused" | "unknown", what the edge tool said). Another run's stored request sent again
        ("replayed") is not THIS attempt: unknown here, and the reading decides."""
        folder = tempfile.mkdtemp(prefix="edge-check-")
        try:
            os.chmod(folder, 0o700)
            path = Path(folder) / "config.json"
            path.touch(mode=0o600)
            path.write_text(json.dumps(config))
            _, out = self.run("--held-update", ident, distribution, etag, str(path))
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        word = out[0] if out else "no answer"
        return ("accepted" if word == "accepted" else "refused" if word == "refused" else "unknown"), f"the edge tool said {word}"

    def release(self, ident):
        rc, _ = self.run("--release", ident)
        if rc != 0:
            raise Refused(f"the change is done, and operation {ident} stays held (see above): make setup-edge ARGS=--route-status")


HELD = Held()


def change(action):
    distribution = find()
    state = load()
    target = "added" if action == "add" else "none"
    held = HELD.hold()                                # edge#route for this whole command; released only when it is done
    status, etag, config, unresolved = settle(distribution, state)
    if holds(config, state) == target:
        if unresolved:
            raise Refused(UNRESOLVED.format(etag=etag) + f"There is nothing to {action} now that would replace it. Nothing is sent; run the "
                          "same command again in a minute")
        etag, config = deployed(distribution)
        if holds(config, state) != target:            # the snapshot that is Deployed is the one that must hold it
            raise Refused(f"the distribution changed while this command waited: it is Deployed and does not hold what was read before; run --status")
        HELD.release(held)
        say(f"nothing to {action}: the distribution {distribution} {'holds the check' if action == 'add' else 'holds nothing of the check'} and is Deployed")
        return 0
    if status != "Deployed":
        raise Refused(f"the distribution is {status}, not Deployed: another change is on its way; nothing was changed")
    if action == "add":
        ok, why = managed(config)
        if not ok:
            raise Refused(f"the distribution does not hold exactly what setup-edge.py manages ({why[0][:200]}); nothing was changed")
        journal = origin_.World().load()[1] or {}
        published = journal.get("published") or {}
        if journal.get("open") or published.get("mode") != "live":
            raise Refused("the origin name is not live with no open change in the mover's journal (make origin ARGS=--status); nothing was changed")
        origin, behaviour = entries(config)
        new, mark = with_entries(config, origin, behaviour), fingerprint(origin, behaviour)
    else:
        origin, behaviour, _ = found(config)
        new, mark = without_entries(config), fingerprint(origin, behaviour)
    # An unresolved group has this very ETag: CloudFront applies at most one change against one ETag, so another attempt
    # against it is safe. It joins the group; the group stays open until the version moves or every attempt was refused.
    attempt = {"action": action, "at": now(), "fingerprint": mark, "outcome": "sending", "detail": None}
    group = state["open"] if unresolved else {"etag": etag, "attempts": []}
    group["attempts"].append(attempt)
    state["open"] = group
    save(state)
    outcome, detail = HELD.update(held, distribution, etag, new)
    attempt.update(outcome=outcome, detail=detail)    # an accepted attempt keeps the new ETag CloudFront gave
    save(state)
    if outcome != "accepted":
        say(f"CloudFront {'refused the change' if outcome == 'refused' else 'gave no answer that settles the change'} ({detail}); reading what holds")
    if settle(distribution, state)[3]:
        raise Refused(UNRESOLVED.format(etag=etag) + "Run the same command again in a minute: it is safe, because CloudFront applies at most "
                      "one change against one ETag")
    etag, config = deployed(distribution)
    if holds(config, state) != target:
        raise Refused("the distribution is Deployed and does not hold what this command wanted"
                      + (f" (CloudFront refused the change: {detail})" if outcome == "refused" else "") + "; run --status")
    HELD.release(held)
    say(f"DONE: the distribution {distribution} is Deployed "
        + (f"with one more origin ({CHECK_ID}: {ORIGIN_NAME} on {PORT}) and one more behaviour ({PATH}, GET and HEAD); everything else is as it was. "
           "The way back: make edge-check ARGS=--remove" if action == "add" else "without the check's origin and behaviour; everything else is as it was read"))
    return 0


def show():
    distribution = find()
    state = load()
    status, etag, config = read(distribution)
    say(f"the distribution {distribution} is {status} (ETag {etag}); origins: {', '.join(str(o.get('Id')) for o in config['Origins']['Items'])}; "
        f"behaviours: {', '.join(str(b.get('PathPattern')) for b in config['CacheBehaviors'].get('Items') or []) or 'none but the default'}")
    try:
        say(f"the check: {'its origin and behaviour are there, as recorded' if holds(config, state) == 'added' else 'nothing of it is there'}")
    except Refused as other:
        say(f"the check: {other}")
    group = state["open"]
    say(f"the record {STATE}: " + ("OPEN against ETag " + group["etag"] + ": " + "; ".join(f"{a['action']} of {a['at']}, {a['outcome']}" for a in group["attempts"])
                                    if group else "no open change")
        + f"; {len(state['done'])} closed")
    return 0


def main(argv):
    if len(argv) != 1 or argv[0] not in ("--add", "--remove", "--status"):
        print(USAGE, file=sys.stderr)
        return 1
    try:
        if argv[0] == "--status":
            return show()
        STATE.parent.mkdir(mode=0o700, exist_ok=True)
        edge_lock()
        return change(argv[0][2:])
    except (Refused, origin_.Unreadable) as stop:
        say(f"NOT DONE: {stop}")
        return 1
    finally:
        if LOCK["fd"] is not None:
            os.close(LOCK["fd"])
            LOCK["fd"] = None


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
