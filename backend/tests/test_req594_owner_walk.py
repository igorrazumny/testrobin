"""REQ-594 step 6 part 4 (b): the owner's random walk (backend/tests/owner_walk.py), TC-REQ-594-79.

The suite runs a small fixed range of seeds, and seventeen planted defects that the walk must find at seeds that are fixed
here: a walk that finds nothing says something only if it finds what is there. Larger searches are run by hand
(`python backend/tests/owner_walk.py 40000 0`); they are a search, not a proof. A defect that needs a failed write at the
very step of an observation, or several failed writes in one step, is rare in a random sequence, and its seeds are large.
"""
import importlib.util
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OWNER = ROOT / "deploy" / "aws" / "lifecycle" / "owner.py"


def load():
    spec = importlib.util.spec_from_file_location("owner_walk", ROOT / "backend" / "tests" / "owner_walk.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


walk = load()


def planted(old, new):
    """The owner with ONE deliberate fault, as a module of its own: its source with `old` replaced by `new`."""
    text = OWNER.read_text()
    assert text.count(old) == 1, old
    module = types.ModuleType("owner_with_a_fault")
    exec(compile(text.replace(old, new), "owner_with_a_fault.py", "exec"), module.__dict__)
    module.Unreadable = walk.suite.owner.Unreadable      # the world raises the suite's own class; the faulty copy must catch that one
    return module


def test_the_walk_finds_nothing_in_a_fixed_range_of_seeds_and_every_kind_of_end_occurs():
    ends, kinds = walk.walk(range(0, 300))
    assert kinds == {}, {key: (seed, text) for key, (seed, text, _) in kinds.items()}
    assert sum(ends.values()) == 300 and set(ends) == {"awake", "asleep", "blocked"} and min(ends.values()) >= 5, ends


# (what is planted, the owner's text, its replacement, the rules that must report it, the seeds that do)
PLANTED = [
    ('a third gate command over an unanswered open', '            if before and before[-1]["admission"] == "open":',
     '            if False:', {'S4'}, [12, 43]),
    ('a refused start sent again by itself', 'phase="halted", open=None, goal=None,',
     'phase="halted", open=None,', {'S2'}, [720, 3293]),
    ('effects on a service that is not settled', '        if settled(snap):                                                  # bound or not',
     '        if False:                                                  # bound or not', {'S1', 'S3'}, [0, 17]),
    ('the back intent taken only after the stop', 'if (back_new or (goal.get("kind") == "back" and phase not in ("starting", "proving", "opening"))) and phase != "asleep":',
     'if back_new and phase in ("unresolved", "halted"):', {'L', 'S1'}, [5, 9]),
    ('asleep without every task read as stopped', 'if not gone or not empty(snap):',
     'if not empty(snap):', {'S7'}, [387, 558]),
    ('asleep while a task that reads as stopped is still listed', 'if not gone or not empty(snap):',
     'if not gone or snap["running"] or snap["pending"] or snap["desired"]:', {'S7'}, [626, 951]),
    ('a goal dropped by a start that was never launched', '            if wake_due or back_new or goal:',
     '            if wake_due or back_new:', {'L', 'S9'}, [84, 657]),       # since v .14 also S9: the goal it drops lets a sleep be acknowledged
    ('a start sent to a service that is not empty', '            if not empty(snap):',
     '            if snap["task"] is not None or snap["desired"] != 0:', {'S2'}, [270, 1023]),
    ('a task listed during an accepted stop is forgotten', '                if seen:                                # EVERY listed task',
     '                if False:                                # EVERY listed task', {'S7'}, [3139, 3724]),
    ('an observation that could not be written is dropped', 'state["phase"], False,\n                  receipt={"stop": op["id"], "kind": "seen", "tasks": seen})',
     'state["phase"], False)', {'S7'}, [195769, 235244]),
    ('a terminal receipt called recorded although its write was not kept', 'if saved == "ok":\n            return "recorded", None, new',
     'if saved != "conflict":\n            return "recorded", None, new', {'S10'}, [937, 3293]),
    ('a late acceptance that an unanswered operation does not take', 'if op["outcome"] != "dispatching" and not (op["outcome"] == "unknown" and outcome in ("accepted", "refused")):',
     'if op["outcome"] != "dispatching":', {'L', 'S10'}, [186, 270]),
    ('an operation that is not there taken for one that cannot appear, without a fence', 'return said, why\n    saved = env.save(version, state)',
     'return said, why\n    saved = "ok"', {'S11'}, [1814, 5722]),      # 2708 until v .14 changed that sequence
    ('the never-sent receipt dropped while its fence is not confirmed', 'if said in ("recorded", "gone"):',
     'if said != "stale":', {'S11'}, [17095, 18466]),
    ('a fence that was not answered taken for confirmed', 'if saved == "ok":\n        return "gone"',
     'if saved != "conflict":\n        return "gone"', {'S11'}, [120764, 139614]),
    ('a sleep asked while asleep never acknowledged (v .14)', '            if int(want["sleep"]) > int(state.get("sleep_seen") or 0):     # asked while asleep',
     '            if False:     # asked while asleep', {'L'}, [21, 39]),
    ('a sleep acknowledged as already asleep before a due start (v .14, P2)', '            if wake_due or back_new or goal:                               # the goal is kept',
     '            if (wake_due or back_new or goal) and int(want["sleep"]) <= int(state.get("sleep_seen") or 0):  # the goal is kept', {'S9'}, [30, 53]),
]


@pytest.mark.parametrize("what, old, new, rules, seeds", PLANTED, ids=[p[0] for p in PLANTED])
def test_the_walk_finds_a_planted_defect(what, old, new, rules, seeds):
    faulty = planted(old, new)
    assert len(seeds) == 2, what                         # an entry without its seeds would pass by showing nothing
    for seed in seeds:
        end, trace = walk.one(seed, faulty)
        assert end.startswith("VIOLATION") and end.split()[1] in rules, (what, seed, end)
        assert trace[-1] == end                          # the trace ends with what was found
        clean, _ = walk.one(seed)                        # and the same sequence on the owner as it is finds nothing
        assert clean in ("awake", "asleep", "blocked"), (seed, clean)


def test_the_tool_replays_one_sequence_and_its_command_line_says_what_it_found(capsys):
    lines = []
    assert walk.replay(7, out=lines.append) in ("awake", "asleep", "blocked")
    assert lines[-1].startswith("seed 7: ") and any("event: " in line for line in lines) and all("| phase " in line for line in lines[:-1])
    assert walk.main(["20", "0"]) == 0
    out = capsys.readouterr().out
    assert "sequences 20 from seed 0; kinds of violation 0" in out
    assert walk.main(["many"]) == 2 and walk.main(["--replay", "7"]) == 0
