"""Tests for parallel test execution (TR-606)."""

from backend.parallel import (
    ParallelRun,
    identify_independent_steps,
    split_steps_for_parallel,
)


# --- Step splitting ---


def test_round_robin_split():
    steps = [{"step_number": i} for i in range(1, 7)]
    sessions = ["s1", "s2"]
    assignments = split_steps_for_parallel(steps, sessions)
    assert len(assignments["s1"]) == 3
    assert len(assignments["s2"]) == 3
    # s1 gets 1, 3, 5; s2 gets 2, 4, 6
    assert assignments["s1"][0]["step_number"] == 1
    assert assignments["s2"][0]["step_number"] == 2


def test_round_robin_three_sessions():
    steps = [{"step_number": i} for i in range(1, 10)]
    sessions = ["s1", "s2", "s3"]
    assignments = split_steps_for_parallel(steps, sessions)
    assert len(assignments["s1"]) == 3
    assert len(assignments["s2"]) == 3
    assert len(assignments["s3"]) == 3


def test_sequential_chunks():
    steps = [{"step_number": i} for i in range(1, 7)]
    sessions = ["s1", "s2"]
    assignments = split_steps_for_parallel(steps, sessions, strategy="sequential_chunks")
    # s1 gets first half, s2 gets second half
    assert assignments["s1"][0]["step_number"] == 1
    assert assignments["s2"][0]["step_number"] == 4


def test_empty_sessions():
    steps = [{"step_number": 1}]
    assignments = split_steps_for_parallel(steps, [])
    assert assignments == {}


def test_single_session():
    steps = [{"step_number": i} for i in range(1, 4)]
    assignments = split_steps_for_parallel(steps, ["s1"])
    assert len(assignments["s1"]) == 3


# --- Independent step identification ---


def test_independent_verify_steps():
    steps = [
        {"action_type": "verify", "step_number": 1},
        {"action_type": "verify", "step_number": 2},
        {"action_type": "verify", "step_number": 3},
    ]
    groups = identify_independent_steps(steps)
    # All verify steps can run together
    assert len(groups) == 1
    assert len(groups[0]) == 3


def test_sequential_click_steps():
    steps = [
        {"action_type": "click", "step_number": 1},
        {"action_type": "type", "step_number": 2},
        {"action_type": "click", "step_number": 3},
    ]
    groups = identify_independent_steps(steps)
    # Each click/type step is its own group
    assert len(groups) == 3


def test_mixed_steps():
    steps = [
        {"action_type": "navigate", "step_number": 1},
        {"action_type": "verify", "step_number": 2},
        {"action_type": "verify", "step_number": 3},
        {"action_type": "click", "step_number": 4},
    ]
    groups = identify_independent_steps(steps)
    assert len(groups) == 3  # [navigate], [verify, verify], [click]


def test_empty_steps():
    groups = identify_independent_steps([])
    assert groups == []


# --- ParallelRun ---


def test_parallel_run_to_dict():
    prun = ParallelRun(
        run_id="pr-1",
        session_ids=["s1", "s2"],
        steps=[{"step_number": 1}, {"step_number": 2}],
    )
    d = prun.to_dict()
    assert d["run_id"] == "pr-1"
    assert d["session_ids"] == ["s1", "s2"]
    assert d["total_steps"] == 2
    assert d["summary"]["total"] == 2


# --- API endpoint ---


def test_parallel_endpoint_no_sessions():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.post("/runs/parallel", json={
        "session_ids": ["nonexistent"],
        "steps": [{"step_number": 1}],
    })
    assert r.status_code == 200
    assert "error" in r.json()


def test_parallel_endpoint_no_steps():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.post("/runs/parallel", json={
        "session_ids": ["s1"],
        "steps": [],
    })
    assert r.status_code == 200
    assert "error" in r.json()
