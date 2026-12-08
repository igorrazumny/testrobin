"""REQ-594 step 6 part 5: the rehearsal's throwaway distribution as the edge tool binds it (the edge contract v .6,
sections 12.1 and 12.2: the step 6 edge route design). Read only: it reads the fixture's
record from this machine and judges what it is given; edge_route.py does every AWS call.

- The throwaway is make edge-fixture's (deploy/aws/edge_fixture_run.py --create --rehearsal): its record
  ~/.testrobin/edge-fixture.json must be a rehearsal run, created, neither retiring nor removed, of this account, region
  and machine (a copied record is refused). The distribution is the record's, never typed.
- Its profile is the record's exact alb configuration (edge_fixture_shape.rehearsal_intended from the RECORDED stand-in
  host, access control and header value) and the contract's section 1 transformation of it (edge_shapes.to_origin).
  A configuration is alb, origin or other by the fixture's COMPLETE comparison with exactly those two; setup-edge.py's
  self-derived template (managed_problems) is never used for a rehearsal.
- The profile's digest binds: the edge tool's binding carries the run and the digest, and every resume compares them.
Standard library only.
"""
import hashlib
import importlib.util
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURE = Path.home() / ".testrobin" / "edge-fixture.json"
RUN = re.compile(r"[0-9a-f]{8}")
DIGEST = re.compile(r"[0-9a-f]{64}")
HEADER = re.compile(r"[0-9a-f]{40}")
DISTRIBUTION = re.compile(r"[A-Z0-9]{10,20}")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fixture_shape = _load("edge_fixture_shape_for_rehearsal", HERE / "edge_fixture_shape.py")


class Unbound(Exception):
    """No rehearsal can be bound now: the text says why; nothing was changed."""


def record(path=None):
    """The fixture's record as plain values, read only; Unbound when there is none or it cannot be read."""
    path = path or FIXTURE
    try:
        state = json.loads(Path(path).read_text())
    except FileNotFoundError:
        raise Unbound(f"there is no throwaway: {path} does not exist (make edge-fixture ARGS=\"--create --rehearsal\")") from None
    except (OSError, ValueError):
        raise Unbound(f"the fixture's record {path} cannot be read") from None
    if not isinstance(state, dict):
        raise Unbound(f"the fixture's record {path} is not that tool's")
    return state


def unusable(state, account, region, machine):
    """Why the record cannot bind a rehearsal now (section 12.2); None when it can."""
    resources = state.get("resources") if isinstance(state.get("resources"), dict) else {}
    d, url, oac = (resources.get(k) if isinstance(resources.get(k), dict) else {} for k in ("distribution", "url", "oac"))
    if state.get("kind") != "rehearsal":
        return "the fixture's record is not a rehearsal run's (make edge-fixture ARGS=\"--create --rehearsal\")"
    if not (isinstance(state.get("run"), str) and RUN.fullmatch(state["run"])):
        return "the record's run is not of the fixture's form"
    if state.get("removed") or state.get("retiring"):
        return f"the rehearsal run {state['run']} is {'removed' if state.get('removed') else 'being removed'}"
    if not state.get("created"):
        return f"the rehearsal run {state['run']} is not created yet (make edge-fixture ARGS=\"--create --rehearsal\")"
    if (state.get("account"), state.get("region")) != (account, region):
        return f"the record is of account {state.get('account')} in {state.get('region')}, not {account} in {region}"
    if state.get("machine") != machine:
        return "the record was made on another machine: a rehearsal runs only where its throwaway was made"
    if not (isinstance(state.get("header"), str) and HEADER.fullmatch(state["header"])):
        return "the record's origin header value is not of its form"
    if not (isinstance(d.get("id"), str) and DISTRIBUTION.fullmatch(d["id"]) and all(isinstance(d.get(k), str) and d[k] for k in ("arn", "domain", "reference"))):
        return "the record does not name its distribution's id, ARN, domain and reference"
    if d["reference"] != fixture_shape.names(state["run"])["reference"]:
        return "the record's distribution carries another run's reference"
    if not (isinstance(url.get("host"), str) and fixture_shape.setup_edge.WAKE_HOST.fullmatch(url["host"])):
        return "the record does not name its function URL's host"
    if not (isinstance(oac.get("id"), str) and re.fullmatch(r"[A-Z0-9]+", oac["id"])):
        return "the record does not name its origin access control"
    return None


class Profile:
    """A rehearsal binding's view of its throwaway (sections 12.1 and 12.2)."""

    def __init__(self, state, shapes):
        n = fixture_shape.names(state["run"])
        d, resources = state["resources"]["distribution"], state["resources"]
        self.run, self.distribution, self.arn, self.domain, self.reference = state["run"], d["id"], d["arn"], d["domain"], d["reference"]
        self.comment = n["comment"]
        self.alb = fixture_shape.rehearsal_intended(n, resources["url"]["host"], resources["oac"]["id"], state["header"])
        self.origin = shapes.to_origin(self.alb)
        self.wake_page = f"https://{self.domain}/_wake/page"
        whole = {"run": self.run, "distribution": self.distribution, "arn": self.arn, "domain": self.domain, "alb": self.alb}
        self.digest = hashlib.sha256(json.dumps(whole, sort_keys=True).encode()).hexdigest()

    def classify(self, config):
        """alb, origin or other, by the fixture's COMPLETE comparison with exactly the two recorded configurations."""
        if not isinstance(config, dict):
            return "other"
        if not fixture_shape.rehearsal_differs(self.alb, config):
            return "alb"
        return "origin" if not fixture_shape.rehearsal_differs(self.origin, config) else "other"

    def read(self, answer):
        """(status, ETag, configuration) from one get-distribution answer, only as the recorded throwaway: its id, ARN
        and domain, no alternate name at all, the run's caller reference and comment; ValueError otherwise."""
        one, etag = answer["Distribution"], answer["ETag"]
        status, config = one["Status"], one["DistributionConfig"]
        aliases = config["Aliases"]
        if ((one["Id"], one["ARN"], one["DomainName"]) != (self.distribution, self.arn, self.domain) or aliases.get("Quantity") != 0 or aliases.get("Items")
                or (config.get("CallerReference"), config.get("Comment")) != (self.reference, self.comment)
                or not all(isinstance(v, str) and v for v in (status, etag))):
            raise ValueError
        for part in ("Origins", "CacheBehaviors"):
            if config[part]["Quantity"] != len(config[part].get("Items") or []):
                raise ValueError
        return status, etag, config
