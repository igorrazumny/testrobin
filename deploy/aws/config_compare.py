"""A complete comparison of a configuration a service gives back with the one that was intended (REQ-594; first written
for the parked measurement's pilot, the parked measurement plan, and moved here so that
the disposable half's distribution is judged by the same rule and not by a copy of it).

differences(actual, wanted, harmless, unordered) gives the paths at which `actual` is not `wanted`; empty means it is
the intent. Every key the intent names must hold the intended value and type; a list the same members in the same
order; and a key the intent does NOT name is a difference too, at any value, unless it is an empty Items list beside a
Quantity of 0, or one of `harmless` (a path with its list indexes written as []) at one of its listed values. Lists
whose path is in `unordered` (indexes written as []) and that hold only strings are compared as the same members, each
as often: their order is the service's. So an intent has to name the inactive form of every optional feature, and
whatever is switched on beside it is found.
"""
import re


def differences(actual, wanted, harmless, unordered, path="config"):
    where = re.sub(r"\[[0-9]+\]", "[]", path)
    if isinstance(wanted, dict):
        if not isinstance(actual, dict):
            return [path]
        found = [d for key in sorted(wanted) for d in differences(actual.get(key), wanted[key], harmless, unordered, f"{path}.{key}")]
        for key in sorted(set(actual) - set(wanted)):
            empty_items = key == "Items" and actual[key] == [] and wanted.get("Quantity") == 0
            if not empty_items and actual[key] not in harmless.get(f"{where}.{key}", ()):
                found.append(f"{path}.{key} (not in the intent)")
        return found
    if isinstance(wanted, list):
        if not isinstance(actual, list) or len(actual) != len(wanted):
            return [path]
        if where in unordered and all(isinstance(x, str) for x in actual + wanted):
            return [] if sorted(actual) == sorted(wanted) else [path]
        return [d for n, item in enumerate(wanted) for d in differences(actual[n], item, harmless, unordered, f"{path}[{n}]")]
    return [] if actual == wanted and type(actual) is type(wanted) else [path]
