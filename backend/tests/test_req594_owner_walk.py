"""REQ-594 step 6 part 4 (b): the owner's random walk (backend/tests/owner_walk.py), TC-REQ-594-79.

The suite runs a small fixed range of seeds, and twenty-two planted defects that the walk must find at seeds that are fixed
here: a walk that finds nothing says something only if it finds what is there. Larger searches are run by hand
(`python backend/tests/owner_walk.py 40000 0`); they are a search, not a proof. A defect that needs a failed write at the
very step of an observation, or several failed writes in one step, is rare in a random sequence, and its seeds are large.

Part 5 (the owner's contract 4b, v .18) reworked the walk's events (the edge tool's route intents) and its seeds, and
added five route defects. Two earlier defects are no longer planted, because the walk of v .17 reaches them too rarely
to fix two seeds (searched to 150000): a third gate command over an unanswered open (a carried open now arises only from
a reopen that a leave abandons) and an observation that could not be written being dropped (one seed found). The
owner suite's own cases for I3 and section 4a.6 still cover both.

v .19: S13 and S14 also ask that a token and a witness carry the evidence of the name live for
the bound process when they are written, and that the awake that ends a way up keeps no token or witness of another
process; two such defects are planted. A changed address under the same task has no event of
its own in the walk: the route traces' own case covers it.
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
    ends, kinds = walk.walk(range(0, 800))              # 800 since v .17: the walk's own retry takes most halts up, so blocked is rarer
    assert kinds == {}, {key: (seed, text) for key, (seed, text, _) in kinds.items()}
    assert sum(ends.values()) == 800 and set(ends) == {"awake", "asleep", "blocked"} and min(ends.values()) >= 5, ends


# (what is planted, the owner's text, its replacement, the rules that must report it, the seeds that do)
PLANTED = [
    ('a halt that keeps its goal, so that a refused start is sent again by itself', 'return dict(state, phase="halted", goal=None, halt=halt, why=why)',
     'return dict(state, phase="halted", halt=halt, why=why)', {'S2', 'L'}, [145, 168]),      # L: the halt kept outside halted reads as Unreadable
    ('effects on a service that is not settled', '        if settled(snap):                                                  # bound or not',
     '        if False:                                                  # bound or not', {'S1', 'S3'}, [14, 16]),
    ('the way up owed to a latched leave taken only after the stop', 'if goal.get("kind") in ("back", "leave") and phase not in ("starting", "publishing", "proving", "opening", "asleep"):',
     'if goal.get("kind") in ("back", "leave") and phase in ("unresolved", "halted"):', {'L', 'S1'}, [26, 28]),
    ('asleep without every task read as stopped', 'if not gone or not empty(snap):',
     'if not empty(snap):', {'S7'}, [544, 656]),
    ('asleep while a task that reads as stopped is still listed', 'if not gone or not empty(snap):',
     'if not gone or snap["running"] or snap["pending"] or snap["desired"]:', {'S7'}, [10, 390]),
    ('a goal dropped by a start that was never launched', '            if wake_due or goal:',
     '            if wake_due:', {'L', 'S9'}, [84, 175]),
    ('a start sent to a service that is not empty', '            if not empty(snap):',
     '            if snap["task"] is not None or snap["desired"] != 0:', {'S2'}, [193, 1347]),
    ('a task listed during an accepted stop is forgotten', '                if seen:                                # EVERY listed task',
     '                if False:                                # EVERY listed task', {'S7'}, [544, 7894]),
    ('a terminal receipt called recorded although its write was not kept', 'if saved == "ok":\n            return "recorded", None, new',
     'if saved != "conflict":\n            return "recorded", None, new', {'S10'}, [210, 18295]),
    ('a late acceptance that an unanswered operation does not take', 'if op["outcome"] != "dispatching" and not (op["outcome"] == "unknown" and outcome in ("accepted", "refused")):',
     'if op["outcome"] != "dispatching":', {'L', 'S10'}, [210, 1433]),
    ('an operation that is not there taken for one that cannot appear, without a fence', 'return said, why\n    saved = env.save(version, state)',
     'return said, why\n    saved = "ok"', {'S11'}, [3564, 4870]),
    ('the never-sent receipt dropped while its fence is not confirmed', 'if said in ("recorded", "gone"):',
     'if said != "stale":', {'S11'}, [10239, 51077]),
    ('a fence that was not answered taken for confirmed', 'if saved == "ok":\n        return "gone"',
     'if saved != "conflict":\n        return "gone"', {'S11'}, [127596, 139313]),
    ('a sleep asked while asleep never acknowledged (v .14)', '            if int(want["sleep"]) > int(state.get("sleep_seen") or 0):     # asked while asleep',
     '            if False:     # asked while asleep', {'L'}, [3, 63]),
    ('a sleep acknowledged as already asleep before a due start (v .14, P2)', 'if wake_due or goal:                                           # the goal is kept',
     'if (wake_due or goal) and int(want["sleep"]) <= int(state.get("sleep_seen") or 0):  # the goal is kept', {'S9'}, [10, 30]),
    # part 5 (4b, v .18)
    ('a sleep taken under a preparation (rule 1)', '(state.get("route") != "direct" or state.get("route_work"))',
     '(state.get("route") not in ("direct", "prepared") or state.get("route_work"))', {'S12', 'S1'}, [291, 340]),
    ('direct granted by a preparation, without a commit (rules 2 and 8)', 'route="direct" if at == "direct" else "prepared")',
     'route="direct")', {'S13'}, [20, 71]),
    ('a back taken without its current witness (rule 5)', 'if at != "leaving" or (left.get("seq"), left.get("gen"), left.get("epoch")) != (route.get("leave"), gen, epoch):',
     'if at != "leaving":', {'S13'}, [38, 50]),
    ('the witness written for the latest leave seen, not the one latched (rules 4 and 6)', 'new.update(left=dict(process, seq=work["seq"]',
     'new.update(left=dict(process, seq=state["leave_seen"]', {'S14'}, [10, 50]),
    ('the way up of a taken retry never runs (rule 9)', 'if goal.get("kind") in ("back", "leave") and phase not in ("starting", "publishing", "proving", "opening", "asleep"):',
     'if goal.get("kind") in ("back", "leave") and phase not in ("starting", "publishing", "proving", "opening", "asleep", "halted"):', {'L'}, [6, 123]),
    # v .19
    ('a leave completed without the name proven live for the bound process', '(state.get("leaving") or {}).get("seq") == work["seq"] and held:',
     '(state.get("leaving") or {}).get("seq") == work["seq"]:', {'S14'}, [907, 3282]),
    ("a commit's work kept over a replacement, so that no token of the new process follows", 'if work is None or work.get("purpose") == "commit":',
     'if work is None:', {'S13'}, [3482, 24126]),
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
