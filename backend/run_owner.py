"""REQ-481 clause 6: who is running a run, and whether that owner is gone.

Plan: revision 5, section 2 item 7. A run's row names its owner: the ECS task
the run runs in and the start id of the process in that task ("<task ARN>#<start id>"). After a stop, the next
process finds rows still reading "running" and has to tell a run whose owner is gone from one that is merely slow.
This module answers that one question and nothing else: it reads, it does not write, and nothing calls it yet.

An owner is "gone" only on evidence of its end:
- it is this task with another start id: the process that was running the run is no longer this task's process;
- ECS says the task's last status is STOPPED;
- ECS says the task is MISSING, for an ARN that is a task of this account, region and cluster, on at least
  MISSING_CHECKS askings that lie at least MISSING_SPAN_S apart from first to last. ECS forgets a stopped task
  after about an hour, and it is eventually consistent, so one "missing" is not yet an end.

Everything else is "alive" (ECS names the task with any other status, or the owner is this very process) or
"unknown": no owner recorded, a name that is no task of this cluster, a call that failed, was throttled or denied,
an answer about another task, a MISSING not yet confirmed. Unknown decides nothing and is asked again.
"""
import json
import os
import re
import time
import urllib.request
import uuid

START_ID = uuid.uuid4().hex      # this process, for as long as it lives
STALE_S = 120                    # a heartbeat older than this makes a run suspect; it is no evidence of an end
MISSING_CHECKS = 3
MISSING_SPAN_S = 180
TASK_ARN = re.compile(r"arn:aws:ecs:([a-z0-9-]+):(\d{12}):task/([A-Za-z0-9_-]+)/([0-9a-f]{32})")
GONE, ALIVE, UNKNOWN = "gone", "alive", "unknown"


def read_task_arn(env=None, fetch=None):
    """This task's ARN as ECS's metadata endpoint gives it, or None when the process does not run in ECS (the
    endpoint is not named). Raises when the endpoint is named and does not answer with a task's ARN: a process in
    ECS that cannot tell which task it is must not guess."""
    env = os.environ if env is None else env
    base = env.get("ECS_CONTAINER_METADATA_URI_V4")
    if not base:
        return None
    if fetch is None:
        def fetch(url):
            with urllib.request.urlopen(url, timeout=3) as answer:  # noqa: S310 - the task's own link-local endpoint
                return answer.read()
    arn = json.loads(fetch(base.rstrip("/") + "/task")).get("TaskARN")
    if not isinstance(arn, str) or not TASK_ARN.fullmatch(arn):
        raise ValueError("the task's metadata did not name a task")
    return arn


def owner_of(task_arn, start_id=START_ID):
    """What a run's row says of the process running it. Outside ECS the task reads "local"."""
    return f"{task_arn or 'local'}#{start_id}"


def parts(owner):
    """(task, start id) of an owner as owner_of writes it, or None for anything else."""
    if not isinstance(owner, str) or owner.count("#") != 1:
        return None
    task, start = owner.split("#")
    return (task, start) if task and start else None


class Owners:
    """Asks whether a run's owner is gone. `me` is this task's ARN (None outside ECS); `ecs` is a client with
    describe_tasks(cluster=, tasks=) as boto3's; `clock` gives seconds."""

    def __init__(self, me, ecs, start_id=START_ID, clock=time.time):
        self.me, self.ecs, self.start_id, self.clock = me, ecs, start_id, clock
        self.missing = {}        # a task's ARN -> the times ECS said it was missing, with no other answer in between

    def verdict(self, owner):
        """(GONE | ALIVE | UNKNOWN, why) for one owner."""
        named = parts(owner)
        if named is None:
            return UNKNOWN, "no owner is recorded"
        task, start = named
        if task == (self.me or "local"):
            if start == self.start_id:
                return ALIVE, "this process"
            return GONE, "the task runs another process than the one that owned the run"
        mine, theirs = TASK_ARN.fullmatch(self.me or ""), TASK_ARN.fullmatch(task)
        if mine is None or theirs is None or theirs.groups()[:3] != mine.groups()[:3]:
            return UNKNOWN, "the owner is no task of this cluster"
        try:
            answer = self.ecs.describe_tasks(cluster=mine.group(3), tasks=[task])
        except Exception as exc:  # noqa: BLE001 - a call that failed, was throttled or denied decides nothing
            return UNKNOWN, f"ECS could not be asked ({type(exc).__name__})"
        found = [t for t in (answer.get("tasks") or []) if isinstance(t, dict) and t.get("taskArn") == task]
        if found:
            self.missing.pop(task, None)
            status = found[0].get("lastStatus")
            if status == "STOPPED":
                return GONE, "ECS says the owner's task has stopped"
            if isinstance(status, str) and status:
                return ALIVE, f"ECS says the owner's task is {status}"
            return UNKNOWN, "ECS named the task without a status"
        said = [f for f in (answer.get("failures") or []) if isinstance(f, dict) and f.get("arn") == task]
        if not said or said[0].get("reason") != "MISSING":
            self.missing.pop(task, None)
            return UNKNOWN, "ECS gave no answer about the owner's task"
        seen = self.missing.setdefault(task, [])
        seen.append(self.clock())
        if len(seen) >= MISSING_CHECKS and seen[-1] - seen[0] >= MISSING_SPAN_S:
            return GONE, f"ECS has said {len(seen)} times over {int(seen[-1] - seen[0])} s that the owner's task is missing"
        return UNKNOWN, "ECS says the owner's task is missing; not yet confirmed"
