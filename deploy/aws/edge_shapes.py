"""REQ-594 step 6 part 5: the distribution's two shapes for the edge tool (its contract, section 1, v .4:
the step 6 edge route design; its code design v3, section 1). Pure: no I/O, no AWS.

- The ALB shape is exactly what setup-edge.py manages (its managed_problems() finds nothing).
- The ORIGIN shape is the alb shape plus three entries this tool owns, and nothing else: the origin testrobin-origin
  (the load balancer's origin as read, with its origin header and timeouts; its own id, origin.app.testrobin.ai, HTTPS
  8443, 1 connection attempt, 2 s), APPENDED to the origins; the default behaviour pointed at it; and the custom error
  responses 502, 503 and 504 leading to /_wake/page with response code 503 and error caching minimum 0.
- to_origin and to_alb are read-modify-write of the configuration AS READ: they change exactly those three entries and
  keep everything else, unrelated configuration included, because UpdateDistribution replaces the whole configuration.
  Neither changes its argument.
- An owned entry that is not exactly ours (an origin with our id or at the origin name that is not the one we make, a
  behaviour other than the default that targets it, error responses that are not ours, the three only in part) is a
  Conflict: it is refused, never overwritten and never taken away.
- fingerprint() normalizes only fields whose order means nothing (a behaviour's method lists, which CloudFront gives
  back in an order of its own); every other list keeps its order (cache behaviours are matched in order).
"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ALB_ID, ORIGIN_ID, WAKE_ID = "testrobin-alb", "testrobin-origin", "testrobin-wake"
ORIGIN_NAME, PORT, WAKE_PATH = "origin.app.testrobin.ai", 8443, "/_wake*"
ERROR_PAGE, ERROR_CODES, RESPONSE_CODE = "/_wake/page", (502, 503, 504), "503"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup_edge = _load("setup_edge_for_shapes", HERE / "setup-edge.py")      # its template and managed_problems(): the alb shape


class Conflict(Exception):
    """The configuration holds an entry of this tool's that is not exactly ours: nothing is changed."""


def errors():
    return {"Quantity": len(ERROR_CODES), "Items": [{"ErrorCode": code, "ResponsePagePath": ERROR_PAGE, "ResponseCode": RESPONSE_CODE,
                                                     "ErrorCachingMinTTL": 0} for code in ERROR_CODES]}


def _items(part):
    return part.get("Items") or [] if isinstance(part, dict) else []


def origin_of(config):
    """The origin this tool adds, made from the load balancer's origin as read (edge_check.entries' rule, with our id)."""
    albs = [o for o in _items(config.get("Origins")) if isinstance(o, dict) and o.get("Id") == ALB_ID]
    if len(albs) != 1 or not _items(albs[0].get("CustomHeaders")) or not isinstance(albs[0].get("CustomOriginConfig"), dict):
        raise Conflict("the load balancer's origin does not read as one origin with its origin header")
    origin = copy.deepcopy(albs[0])
    origin.update(Id=ORIGIN_ID, DomainName=ORIGIN_NAME, ConnectionAttempts=1, ConnectionTimeout=2)
    origin["CustomOriginConfig"]["HTTPSPort"] = PORT
    return origin


def wake_route(config):
    """Whether the /_wake* route is there: its origin, and a behaviour for that path to it."""
    return (any(isinstance(o, dict) and o.get("Id") == WAKE_ID for o in _items(config.get("Origins")))
            and any(isinstance(b, dict) and b.get("PathPattern") == WAKE_PATH and b.get("TargetOriginId") == WAKE_ID for b in _items(config.get("CacheBehaviors"))))


def ours(config):
    """"none" when nothing of this tool's is there, "all" when exactly its three entries are; otherwise Conflict."""
    if not isinstance(config, dict) or not isinstance(config.get("DefaultCacheBehavior"), dict):
        raise Conflict("the configuration does not read as one distribution's configuration")
    found = [o for o in _items(config.get("Origins")) if isinstance(o, dict)
             and (o.get("Id") == ORIGIN_ID or str(o.get("DomainName", "")).rstrip(".").lower() == ORIGIN_NAME)]
    users = [b.get("PathPattern") for b in _items(config.get("CacheBehaviors")) if isinstance(b, dict) and b.get("TargetOriginId") == ORIGIN_ID]
    if users or ORIGIN_ID in json.dumps(config.get("OriginGroups") or {}):
        raise Conflict(f"something else uses the origin {ORIGIN_ID}: {users or 'an origin group'}")
    default, responses = config["DefaultCacheBehavior"].get("TargetOriginId"), config.get("CustomErrorResponses")
    if not found and default == ALB_ID and isinstance(responses, dict) and responses.get("Quantity") == 0 and not _items(responses):
        return "none"
    if len(found) == 1 and found[0] == origin_of(config) and default == ORIGIN_ID and responses == errors():
        return "all"
    raise Conflict("the distribution holds this tool's entries only in part, or entries at its origin that are not its own "
                   f"(origins at the origin name {[o.get('Id') for o in found]}, the default behaviour to {default}, "
                   f"{(responses or {}).get('Quantity') if isinstance(responses, dict) else responses} error responses)")


def to_origin(config):
    """The configuration as read with this tool's three entries added; Conflict when any is there already, or when the
    /_wake* route is not there (the error page would have no origin)."""
    if ours(config) != "none":
        raise Conflict("the distribution holds this tool's entries already")
    if not wake_route(config):
        raise Conflict("the distribution has no /_wake* route: the waking page, where errors lead, would have no origin")
    new = copy.deepcopy(config)
    new["Origins"]["Items"] = _items(new["Origins"]) + [origin_of(config)]
    new["Origins"]["Quantity"] = len(new["Origins"]["Items"])
    new["DefaultCacheBehavior"]["TargetOriginId"] = ORIGIN_ID
    new["CustomErrorResponses"] = errors()
    return new


def to_alb(config):
    """The configuration as read with exactly this tool's three entries taken away; Conflict unless all three are there."""
    if ours(config) != "all":
        raise Conflict("the distribution does not hold exactly this tool's entries")
    new = copy.deepcopy(config)
    new["Origins"]["Items"] = [o for o in new["Origins"]["Items"] if o.get("Id") != ORIGIN_ID]
    new["Origins"]["Quantity"] = len(new["Origins"]["Items"])
    new["DefaultCacheBehavior"]["TargetOriginId"] = ALB_ID
    new["CustomErrorResponses"] = {"Quantity": 0}
    return new


def classify(config):
    """"alb" | "origin" | "other": alb when setup-edge.py manages the configuration as it is; origin when exactly this
    tool's three entries are there and the configuration without them is the alb shape; anything else is other."""
    try:
        mine = ours(config)
    except Conflict:
        return "other"
    if mine == "none":
        return "alb" if not setup_edge.managed_problems(config) else "other"
    return "origin" if wake_route(config) and not setup_edge.managed_problems(to_alb(config)) else "other"


def fingerprint(config):
    """sha256 of the configuration, with only a behaviour's two method lists taken as sets (CloudFront's own order)."""
    norm = copy.deepcopy(config)
    behaviours = [norm.get("DefaultCacheBehavior")] + list(_items(norm.get("CacheBehaviors"))) if isinstance(norm, dict) else []
    for behaviour in behaviours:
        methods = behaviour.get("AllowedMethods") if isinstance(behaviour, dict) else None
        for part in (methods, methods.get("CachedMethods") if isinstance(methods, dict) else None):
            if isinstance(part, dict) and isinstance(part.get("Items"), list):
                part["Items"] = sorted(map(str, part["Items"]))
    return hashlib.sha256(json.dumps(norm, sort_keys=True).encode()).hexdigest()
