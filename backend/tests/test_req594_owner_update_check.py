"""REQ-594 step 6: the target checks (i) to (iv) of make owner ARGS=--update (deploy/aws/owner_update_check.py, run
by owner_update.target_checks, each in a process of its own; the adapter's contract, section 15, v .24). The input is
what prepare() gives on the update suite's stand-ins; the targets are this checkout's own five modules, and the same
modules with one planted defect each. No AWS, no network: the checks close it themselves."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


suite = _load("owner_update_run_suite_for_checks", ROOT / "backend/tests/test_req594_owner_update_run.py")
up, cli = suite.up, suite.cli
OWN = {name: (ROOT / "deploy/aws/lifecycle" / name).read_bytes() for name in cli.MODULES}


def prepared(tmp_path, phase="awake"):
    world = suite.World(tmp_path, phase=phase)
    _, data = up.prepare(None, world.cli(), world.kwargs()["clients"], suite.Git(), world.clock.now, suite.ATTEMPT)
    return data


def planted(module, old, new):
    files = dict(OWN)
    text = files[module].decode()
    assert text.count(old) == 1, (module, old)
    files[module] = text.replace(old, new).encode()
    return files


def test_this_checkouts_own_modules_pass_all_four_checks_awake_and_asleep(tmp_path):
    assert up.target_checks(OWN, prepared(tmp_path / "awake")) == []
    assert up.target_checks(OWN, prepared(tmp_path / "asleep", "asleep")) == []


def test_the_input_is_the_frozen_and_the_restored_item_exactly(tmp_path):
    data = prepared(tmp_path)
    frozen, restored = data["frozen_item"], data["restored_item"]
    assert json.loads(frozen["owner"]["S"])["updating"]["attempt"] == suite.ATTEMPT and frozen["owner_version"] == {"N": "8"}
    assert json.loads(restored["owner"]["S"]) == data["state"] == suite.at_rest() and restored["origin_version"] == {"N": "31"}
    assert frozen["origin_journal"] == restored["origin_journal"] and data["environment"] == suite.ENV


def test_a_handler_that_calls_a_trap_fails_i_even_when_it_catches_it(tmp_path):
    files = planted("owner_function.py", "        _FUNCTION = Function(world, owner, owner_world)\n",
                    "        _FUNCTION = Function(world, owner, owner_world)\n"
                    "        try:\n            clients['ecs'].describe_services(cluster='testrobin')\n        except Exception:\n            pass\n")
    problems = up.target_checks(files, prepared(tmp_path))
    assert len(problems) == 1 and problems[0].startswith("(handler)") and "ecs.describe_services" in problems[0]


def test_a_step_that_acts_on_updating_fails_i_and_ii(tmp_path):
    files = planted("owner.py", "        phase = state.get(\"phase\")\n",
                    "        phase = state.get(\"phase\")\n        if phase == \"updating\":\n            env.wanted()\n")
    problems = up.target_checks(files, prepared(tmp_path))
    assert [problem[:9] for problem in problems] == ["(handler)", "(step) th"]
    assert "intent#live" in problems[0] and "env.wanted" in problems[1]


def test_a_target_whose_store_cannot_read_the_restored_item_fails_iii(tmp_path):
    files = planted("owner_store.py", "    if not found or found[0] < 1 or not isinstance(found[1], dict):",
                    "    if not found or found[0] < 1 or found[0] in (9, 31) or not isinstance(found[1], dict):")      # the restored versions
    problems = up.target_checks(files, prepared(tmp_path))
    assert [problem.split(")")[0] for problem in problems] == ["(read"]


def test_a_step_that_cannot_read_the_restored_state_fails_iv(tmp_path):
    files = planted("owner.py", "            return result(\"idle\", \"awake; nothing is wanted\", phase)",
                    "            raise Unreadable(\"a member this code does not read\")")
    problems = up.target_checks(files, prepared(tmp_path))
    assert len(problems) == 1 and problems[0].startswith("(rest)") and "'stopped'" in problems[0]


def test_a_check_that_writes_no_verdict_fails(tmp_path):
    files = planted("owner.py", "def step(env, receipt=None):\n", "import os\nos._exit(3)\n\n\ndef step(env, receipt=None):\n")
    problems = up.target_checks(files, prepared(tmp_path))
    assert len(problems) == 4 and all("wrote no verdict (exit 3)" in problem for problem in problems)


def test_the_network_is_closed_in_a_check(tmp_path):
    files = planted("owner.py", "def step(env, receipt=None):\n",
                    "def step(env, receipt=None):\n    import socket\n    try:\n        socket.create_connection(('example.invalid', 443))\n    except Exception:\n        pass\n    return _step(env, receipt)\n\n\ndef _step(env, receipt=None):\n")
    problems = up.target_checks(files, prepared(tmp_path))
    assert problems and all("the network: create_connection" in problem for problem in problems if not problem.startswith("(read"))


def test_a_step_that_answers_anything_but_stopped_on_updating_fails_i_and_ii(tmp_path):
    files = planted("owner.py", "        phase = state.get(\"phase\")\n",
                    "        phase = state.get(\"phase\")\n        if phase == \"updating\":\n            return result(\"idle\", \"frozen\", phase)\n")
    problems = up.target_checks(files, prepared(tmp_path))
    assert [problem.split(")")[0] for problem in problems] == ["(handler", "(step"]


def test_a_step_that_keeps_the_receipt_fails_ii(tmp_path):
    files = planted("owner.py", "        phase = state.get(\"phase\")\n",
                    "        phase = state.get(\"phase\")\n        if phase == \"updating\":\n            return result(\"stopped\", \"frozen\", phase)\n")
    problems = up.target_checks(files, prepared(tmp_path))
    assert len(problems) == 1 and problems[0].startswith("(step)") and "receipt back" in problems[0]


def test_a_store_that_reads_other_versions_fails_iii(tmp_path):
    files = planted("owner_store.py", "        found = int(v[\"N\"]), json.loads(j[\"S\"])", "        found = int(v[\"N\"]) - 1, json.loads(j[\"S\"])")
    problems = up.target_checks(files, prepared(tmp_path))
    assert len(problems) == 1 and problems[0].startswith("(read)")


def test_a_handler_whose_own_answer_is_not_stopped_fails_i(tmp_path):
    files = planted("owner_function.py", '"state": got and got["state"],', '"state": "idle",')
    problems = up.target_checks(files, prepared(tmp_path))
    assert len(problems) == 1 and problems[0].startswith("(handler)") and "not stopped" in problems[0]


def test_a_configured_entry_point_the_target_does_not_have_fails_i(tmp_path):
    data = dict(prepared(tmp_path), handler="owner_function.no_such_handler")
    problems = up.target_checks(OWN, data)
    assert len(problems) == 1 and problems[0].startswith("(handler)") and "not in the target" in problems[0]


def test_a_handler_that_loads_another_table_fails_i(tmp_path):
    files = planted("owner_function.py", "        world = owner_world.World(clients, owner_world.config(),",
                    "        clients['dynamodb'].get_item(TableName='another-lifecycle-table', Key={'pk': {'S': 'app'}}, ConsistentRead=True)\n"
                    "        world = owner_world.World(clients, owner_world.config(),")
    problems = up.target_checks(files, prepared(tmp_path))
    assert len(problems) == 1 and problems[0].startswith("(handler)") and "another-lifecycle-table" in problems[0]


def test_a_store_that_reads_another_table_fails_iii(tmp_path):
    files = planted("owner_store.py", "self.ddb.get_item(TableName=self.table, Key=KEY, ConsistentRead=True)",
                    "self.ddb.get_item(TableName='another-lifecycle-table', Key=KEY, ConsistentRead=True)")
    problems = up.target_checks(files, prepared(tmp_path))
    assert any(problem.startswith("(read)") and "another-lifecycle-table" in problem for problem in problems), problems
