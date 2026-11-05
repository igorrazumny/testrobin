"""REQ-064: the release agent, a small A2A client agent that hands TestRobin a test.

It finds TestRobin through its agent card, hands it a test as an A2A task, follows the
task, and prints each step's result and the report address. It exits 0 only when
TestRobin ran the whole test to completion and every requested step passed, read from
the result's status and step counts (REQ-064 clause 7), and 1 otherwise. `make
a2a-release-check` runs it with the key from SSM in TESTROBIN_A2A_KEY, never on the
command line.

    a2a_release_agent.py [--url https://app.testrobin.ai] [--steps FILE] [--timeout 600]
"""
import argparse
import asyncio
import os
import sys
import uuid

import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers.proto_helpers import get_artifact_text, new_text_part
from a2a.types import (AgentCard, GetTaskRequest, Message, Role, SendMessageConfiguration,
                       SendMessageRequest, TaskState)
from google.protobuf import json_format

KEY_ENV = "TESTROBIN_A2A_KEY"
# A public practice site for test automation; it shows its demo login on the page itself.
DEMO_TEST = """Open https://the-internet.herokuapp.com/login
Type 'tomsmith' into the 'Username' field
Type 'SuperSecretPassword!' into the 'Password' field
Click 'Login'
Check that the page says 'You logged into a secure area!'"""
DONE = ("TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")


def _said(task):
    return " ".join(p.text for p in task.status.message.parts)


async def run(url, steps, key, timeout_s=600, poll_s=5.0, transport=None, out=print):
    """Hand TestRobin the test; returns the exit code."""
    base = url.rstrip("/")
    async with httpx.AsyncClient(transport=transport, timeout=60) as plain:
        reply = await plain.get(base + "/.well-known/agent-card.json")
        reply.raise_for_status()
        card = json_format.ParseDict(reply.json(), AgentCard(), ignore_unknown_fields=True)
    iface = card.supported_interfaces[0]
    out(f"Found {card.name} at {iface.url} (A2A {iface.protocol_version}): {card.skills[0].name}")
    async with httpx.AsyncClient(transport=transport, timeout=60,
                                 headers={"Authorization": f"Bearer {key}"}) as http:
        client = await create_client(card, ClientConfig(httpx_client=http, streaming=False))
        request = SendMessageRequest(
            message=Message(role=Role.ROLE_USER, message_id=str(uuid.uuid4()), parts=[new_text_part(steps)]),
            configuration=SendMessageConfiguration(return_immediately=True))
        task = None
        async for response in client.send_message(request):
            if response.HasField("task"):
                task = response.task
                break
        if task is None:
            out("TestRobin sent no task back.")
            return 1
        state, said = TaskState.Name(task.status.state), _said(task)
        out(f"Task {task.id}: {state}: {said}")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while state not in DONE and loop.time() < deadline:
            await asyncio.sleep(poll_s)
            task = await client.get_task(GetTaskRequest(id=task.id))
            state, now = TaskState.Name(task.status.state), _said(task)
            if now != said:
                out(f"  {state}: {now}")
                said = now
    if state not in DONE:
        out(f"The task did not finish within {timeout_s} s; it is still {state}.")
        return 1
    result = "\n".join(get_artifact_text(a) for a in task.artifacts)
    if result:
        out(result)
    meta = {}
    for artifact in task.artifacts:
        meta.update(json_format.MessageToDict(artifact.metadata))
    status = meta.get("testrobin_status", "unknown")
    total, done = int(meta.get("steps_total", 0)), int(meta.get("steps_passed", 0))
    requested = len([line for line in steps.splitlines() if line.strip()])
    passed = (state == "TASK_STATE_COMPLETED" and status == "completed"
              and total == requested and done == total)
    out(f"Release check: {'PASSED' if passed else 'NOT PASSED'} ({state}, test {status}, "
        f"{done} of {total} steps passed" + ("" if total == requested else f", {requested} requested") + ")")
    return 0 if passed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Hand TestRobin a test through A2A and follow it.")
    parser.add_argument("--url", default="https://app.testrobin.ai")
    parser.add_argument("--steps", help="a file with the test in plain English, one step per line")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args(argv)
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        print(f"{KEY_ENV} is not set: make a2a-release-check reads it from SSM.", file=sys.stderr)
        return 2
    steps = open(args.steps, encoding="utf-8").read() if args.steps else DEMO_TEST
    return asyncio.run(run(args.url, steps, key, timeout_s=args.timeout))


if __name__ == "__main__":
    sys.exit(main())
