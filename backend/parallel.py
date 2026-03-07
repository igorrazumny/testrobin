"""TestRobin Parallel Execution — run tests across multiple sessions (TR-606).

Distributes test steps across multiple connected browser sessions for
faster execution. Steps are assigned round-robin to available sessions.
Results are aggregated back into a single run report.
"""

import asyncio
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from backend.orchestrator import (
    ExecutionRun,
    RunStatus,
    StepResult,
    StepStatus,
    _execute_step,
    active_runs,
)

logger = logging.getLogger("testrobin")

# Thread pool for parallel execution coordination
_parallel_executor = ThreadPoolExecutor(max_workers=2)


class ParallelRun:
    """Manages parallel execution across multiple sessions."""

    __slots__ = ("run_id", "session_ids", "steps", "status",
                 "results", "started_at", "finished_at")

    def __init__(self, run_id: str, session_ids: list[str], steps: list[dict]):
        self.run_id = run_id
        self.session_ids = session_ids
        self.steps = steps
        self.status = RunStatus.PENDING
        self.results: list[StepResult] = []
        self.started_at: float | None = None
        self.finished_at: float | None = None

    def to_dict(self) -> dict:
        passed = sum(1 for r in self.results if r.status == StepStatus.PASSED)
        failed = sum(1 for r in self.results if r.status == StepStatus.FAILED)
        skipped = sum(1 for r in self.results if r.status == StepStatus.SKIPPED)
        errors = sum(1 for r in self.results if r.status == StepStatus.ERROR)
        return {
            "run_id": self.run_id,
            "session_ids": self.session_ids,
            "status": self.status.value,
            "total_steps": len(self.steps),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "results": [r.to_dict() for r in self.results],
            "summary": {
                "passed": passed, "failed": failed,
                "skipped": skipped, "errors": errors,
                "total": len(self.steps),
            },
        }


def split_steps_for_parallel(
    steps: list[dict],
    session_ids: list[str],
    strategy: str = "round_robin",
) -> dict[str, list[dict]]:
    """Split steps across sessions.

    Strategies:
    - round_robin: distribute evenly across sessions
    - sequential_chunks: give each session a contiguous block

    Returns: {session_id: [steps]}
    """
    if not session_ids:
        return {}

    assignments: dict[str, list[dict]] = {sid: [] for sid in session_ids}

    if strategy == "sequential_chunks":
        chunk_size = max(1, len(steps) // len(session_ids))
        for i, step in enumerate(steps):
            idx = min(i // chunk_size, len(session_ids) - 1)
            assignments[session_ids[idx]].append(step)
    else:
        # round_robin (default)
        for i, step in enumerate(steps):
            sid = session_ids[i % len(session_ids)]
            assignments[sid].append(step)

    return assignments


def identify_independent_steps(steps: list[dict]) -> list[list[int]]:
    """Identify groups of steps that can run in parallel.

    Steps with sequential dependencies (e.g., navigate then type) must run
    in order. Steps with no dependencies can run in parallel.

    Returns list of groups, where each group is a list of step indices
    that can run concurrently.
    """
    if not steps:
        return []

    # Simple heuristic: verify/wait steps are independent,
    # navigate/type/click steps form sequential chains
    sequential_actions = {"navigate", "type", "click", "select", "clear"}
    independent_actions = {"verify", "wait", "scroll"}

    groups = []
    current_group = [0]

    for i in range(1, len(steps)):
        action = steps[i].get("action_type", "click")
        prev_action = steps[i - 1].get("action_type", "click")

        # If both current and previous are independent, group them
        if action in independent_actions and prev_action in independent_actions:
            current_group.append(i)
        else:
            groups.append(current_group)
            current_group = [i]

    if current_group:
        groups.append(current_group)

    return groups


async def execute_parallel_run(
    parallel_run: ParallelRun,
    session_senders: dict[str, callable],
    session_queues: dict[str, asyncio.Queue],
) -> ParallelRun:
    """Execute steps in parallel across multiple sessions.

    Each session runs its assigned subset of steps independently.
    Results are collected and ordered by step number.
    """
    parallel_run.status = RunStatus.RUNNING
    parallel_run.started_at = time.time()
    active_runs[parallel_run.run_id] = parallel_run

    assignments = split_steps_for_parallel(
        parallel_run.steps, parallel_run.session_ids
    )

    try:
        # Create tasks for each session
        tasks = []
        for sid, steps in assignments.items():
            if not steps:
                continue
            sender = session_senders.get(sid)
            queue = session_queues.get(sid)
            if sender and queue:
                tasks.append(
                    _execute_session_steps(sid, steps, sender, queue)
                )

        # Run all sessions concurrently
        all_results = await asyncio.gather(*tasks, return_exceptions=True)

        # Flatten and sort results by step number
        for result_list in all_results:
            if isinstance(result_list, Exception):
                logger.error("Session execution error: %s", result_list)
                continue
            parallel_run.results.extend(result_list)

        parallel_run.results.sort(key=lambda r: r.step_number)
        parallel_run.status = RunStatus.COMPLETED

    except Exception as e:
        logger.error("Parallel run %s failed: %s", parallel_run.run_id, e)
        parallel_run.status = RunStatus.ABORTED

    finally:
        parallel_run.finished_at = time.time()

    return parallel_run


async def _execute_session_steps(
    session_id: str,
    steps: list[dict],
    ws_send: callable,
    ws_queue: asyncio.Queue,
) -> list[StepResult]:
    """Execute a subset of steps on a single session."""
    results = []
    for i, step in enumerate(steps):
        step_idx = step.get("step_number", i + 1)
        result = await _execute_step(step, step_idx, ws_send, ws_queue)
        results.append(result)
    return results
