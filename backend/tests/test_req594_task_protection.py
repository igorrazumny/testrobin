"""REQ-594 phase 2, step 3c: the app has the ECS agent protect its own task while it has work (backend/task_protection.py).

The answers, the manager, the calls and the minute check, against the stand-in in backend/tests/protection_stand_in.py
(a real local HTTP server for the ECS agent and the task metadata endpoint) on a virtual clock. The gates in front of
the starts are in test_req594_task_protection_gates.py. Plan: the step 3c plan, revision 3.
"""
import asyncio
import datetime
import threading
import time

import pytest

from backend import task_protection as tp
from backend.tests.protection_stand_in import (ARN, CLEAR, ENABLE, HOUR, OFF, agent, manager, on, run,  # noqa: F401
                                               slow)


def test_the_setting_is_off_or_observe_and_never_guessed():
    both = {"ECS_AGENT_URI": "http://169.254.170.2/api/t", "ECS_CONTAINER_METADATA_URI_V4": "http://169.254.170.2/v4/t"}
    assert tp.mode({}) == "off" and tp.mode({"TASK_PROTECTION": " Off "}) == "off"
    assert tp.mode({"TASK_PROTECTION": "observe", **both}) == "observe"
    for env in ({"TASK_PROTECTION": "observe"}, {"TASK_PROTECTION": "observe", "ECS_AGENT_URI": "http://a"},
                {"TASK_PROTECTION": "observe", "ECS_CONTAINER_METADATA_URI_V4": "http://m"},
                {"TASK_PROTECTION": "on", **both}, {"TASK_PROTECTION": "enforce", **both}):
        with pytest.raises(SystemExit):
            tp.mode(env)


def test_the_expiry_is_read_from_epoch_time_and_iso_8601_and_nothing_else():
    utc = datetime.timezone.utc
    assert tp.expiry(1_800_000_000) == 1_800_000_000.0
    assert tp.expiry(1_800_000_000_000) == 1_800_000_000.0                      # milliseconds
    assert tp.expiry("2027-01-15T10:00:00.123Z") == datetime.datetime(2027, 1, 15, 10, 0, 0, 123000, tzinfo=utc).timestamp()
    assert tp.expiry("2027-01-15T11:00:00+01:00") == datetime.datetime(2027, 1, 15, 10, 0, tzinfo=utc).timestamp()
    for bad in (None, "", "tomorrow", "2027-01-15T10:00:00", True, {}, [], float("nan"), float("inf"), -float("inf")):
        assert tp.expiry(bad) is None                                            # no zone, not finite: no time


def test_an_enable_counts_only_with_the_protection_a_far_expiry_and_this_tasks_arn(agent):
    a = tp.Agent(agent.base, agent.metadata, timeout=2.0)
    nan = b'{"protection": {"ProtectionEnabled": true, "ExpirationDate": NaN, "TaskArn": "' + ARN.encode() + b'"}}'
    answers_and_outcomes = [
        (on(), "confirmed"),
        (on(HOUR, fmt=lambda s: time.time() + s), "confirmed"),                       # epoch seconds
        (on(HOUR, fmt=lambda s: (time.time() + s) * 1000), "confirmed"),              # epoch milliseconds
        (on(10 * 60), "unclear"),                        # on, so it applied, but too short: maybe on, unconfirmed
        ((200, nan, 0), "unclear"),                      # on, with no readable expiry
        ((200, {"failure": {"Arn": ARN, "Reason": "TASK_NOT_VALID", "Detail": None}}, 0), "refused"),
        ((400, {"error": {"Code": "AccessDeniedException", "Message": "not authorized"}}, 0), "refused"),
        ((400, {"error": {"Code": "ThrottlingException", "Message": "slow down"}}, 0), "refused"),
        ((200, {"error": {"Code": "RequestCanceled", "Message": "Timed out calling Amazon ECS"}}, 0), "unclear"),
        ((500, {"error": {"Code": "ServerException", "Message": "?"}}, 0), "unclear"),  # a code not known to refuse
        ((200, b"not json", 0), "unclear"),              # it reached the agent; what it did is unknown
        ((200, {"protection": {"TaskArn": ARN}}, 0), "unclear"),                      # no ProtectionEnabled
        ((200, {"protection": {"ProtectionEnabled": False, "TaskArn": ARN}}, 0), "refused"),
        (on(HOUR, arn=ARN[:-1] + "9"), "unclear"),       # not this task's answer
    ]
    agent.answer(*[answer for answer, _ in answers_and_outcomes])
    outcomes = [a.set(True)[0] for _ in answers_and_outcomes]
    assert outcomes == [outcome for _, outcome in answers_and_outcomes]
    assert agent.seen[0] == ("PUT", tp.STATE_PATH, ENABLE)
    assert agent.metadata_reads == 1                                             # this task's ARN is read once


def test_a_clear_and_a_read(agent):
    a = tp.Agent(agent.base, agent.metadata, timeout=2.0)
    no_expiry = (200, {"protection": {"ProtectionEnabled": True, "ExpirationDate": None, "TaskArn": ARN}}, 0)
    agent.answer(OFF, on(), OFF, on(), no_expiry, on(HOUR, arn=ARN[:-1] + "9"), on(-60))
    assert a.set(False)[:2] == ("confirmed", "")
    assert a.set(False)[0] == "refused"                                          # the answer still shows it on
    assert agent.seen[0][2] == CLEAR
    # off; on; on without an expiry is unknown; another task's answer is unknown; an expired protection is off
    assert [a.get()[0] for _ in range(5)] == ["off", "on", "unknown", "unknown", "off"]


def test_no_answer_is_unclear_and_no_connection_is_refused(agent):
    a = tp.Agent(agent.base, agent.metadata, timeout=0.5)
    agent.answer(slow(on(), 1.5))
    assert a.set(True)[0] == "unclear"                                           # it may still land later
    closed = tp.Agent("http://127.0.0.1:9", "http://127.0.0.1:9", timeout=0.5)    # nothing listens there
    assert closed.set(True)[0] == "refused" and closed.get()[0] == "unknown"


@pytest.mark.parametrize("lost", ["drop", "reset", "truncate"])
def test_a_reply_lost_after_the_request_arrived_is_unclear_never_no_connection(agent, lost):
    """The agent got the clear (and may have applied it), then the reply was lost. The
    clear is unclear, the belief in a standing grant goes, the uncertainty is reported, and the next start does not
    pass on the old grant."""
    m, _, counts = manager(agent)
    counts["run_tasks"] = 1
    agent.answer(on())
    assert run(m.gate(5)) is True
    counts["run_tasks"] = 0
    agent.answer((200, lost, 0))

    async def work_ends():
        m.changed()
        await m._call

    run(work_ends())
    assert agent.puts()[-1] == CLEAR and m.last["outcome"] == "unclear"
    state = m.state()
    assert state["protected"] is False and state["maybe_on"] is True and state["unclear_clears"] == 1
    counts["run_tasks"] = 1
    agent.answer(on())
    assert run(m.gate(5)) is True and agent.puts()[-1] == ENABLE   # enabled again, not the old grant's fast path


def test_an_enable_whose_reply_is_lost_is_cleared_once_work_ends(agent):
    """An enable that may have applied is not forgotten: when nothing is wanted any more, it is cleared."""
    m, clock, counts = manager(agent)
    counts["run_tasks"] = 1
    agent.answer((200, "drop", 0))
    assert run(m.gate(5)) is False and m.maybe_on
    counts["run_tasks"] = 0
    clock.now += 61                              # past the retry wait
    agent.answer(OFF)
    run(m.check())
    assert agent.puts() == [ENABLE, CLEAR] and not m.maybe_on


def test_an_answer_that_cannot_be_attributed_to_this_task_confirms_nothing(agent):
    agent.arn = None                                                             # the metadata endpoint fails
    a = tp.Agent(agent.base, agent.metadata, timeout=2.0)
    agent.answer(on(), on())
    assert a.set(True)[:2] == ("unclear", "this task's ARN could not be read")
    agent.arn = ARN
    assert a.set(True)[0] == "confirmed"                                         # asked again on the next call


def test_a_burst_of_starts_makes_one_call_and_each_waits_for_it(agent):
    m, _, counts = manager(agent)
    counts["run_tasks"] = 1                      # the starts' work, so nothing clears afterwards
    agent.answer(slow(on(), 0.3))

    async def burst():
        async def one():
            with m.admission():
                return await m.gate(5)
        return await asyncio.gather(*[one() for _ in range(5)])

    assert run(burst()) == [True] * 5
    assert agent.puts() == [ENABLE]


def test_a_standing_grant_lets_a_start_through_at_once_also_during_a_renewal(agent):
    m, clock, counts = manager(agent)
    counts["run_tasks"] = 1
    agent.answer(on())
    assert run(m.gate(5)) is True
    clock.now += 35 * 60                         # 25 minutes left: a renewal is due, the fast path still holds
    agent.answer(slow(on(), 1.0))

    async def renewal_in_flight():
        renewal = m.converge()
        await asyncio.sleep(0.2)
        began = time.monotonic()
        assert await m.gate(5) is True
        waited = time.monotonic() - began
        await renewal
        return waited

    assert run(renewal_in_flight()) < 0.1
    assert agent.puts() == [ENABLE, ENABLE]


def test_a_start_during_a_clear_waits_for_it_and_a_new_enable(agent):
    m, _, counts = manager(agent, timeout=3.0)
    agent.answer(on(), slow(OFF, 0.8), on())

    async def scenario():
        with m.admission():
            assert await m.gate(5)
        await asyncio.sleep(0.2)                 # no work counted: the clear went out and waits for its answer
        assert m.clearing
        with m.admission():
            assert await m.gate(5) is True       # waits for the clear, then for a new enable
            counts["run_tasks"] = 1              # the route spawned its run before answering

    run(scenario())
    assert agent.puts() == [ENABLE, CLEAR, ENABLE] and m.left() > tp.FAST_LEFT


def test_a_cancelled_start_leaves_the_call_running_and_its_answer_recorded(agent):
    m, _, counts = manager(agent, timeout=3.0)
    counts["run_tasks"] = 1
    agent.answer(slow(on(), 0.6))

    async def scenario():
        start = asyncio.create_task(m.gate(5))
        await asyncio.sleep(0.1)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        await m.converge()                       # the same call, still in flight

    run(scenario())
    assert agent.puts() == [ENABLE] and m.last["outcome"] == "confirmed" and m.left() > tp.FAST_LEFT


def test_the_hold_lasts_from_the_gate_through_the_counted_work_then_lifts(agent):
    m, _, counts = manager(agent)
    agent.answer(on(), OFF)

    async def scenario():
        with m.admission():
            assert await m.gate(5)
            counts["admission_held"] = True      # a folder run took the slot before it answered
        assert m.left() > 0 and agent.puts() == [ENABLE]
        counts["admission_held"], counts["run_tasks"] = False, 1   # one of its children runs
        m.changed()
        await asyncio.sleep(0.05)
        assert agent.puts() == [ENABLE]
        counts["run_tasks"] = 0                  # all done
        m.changed()
        await m.converge()

    run(scenario())
    assert m.left() == 0 and agent.puts() == [ENABLE, CLEAR]


def test_observe_mode_lets_an_unconfirmed_start_go_on_and_counts_it(agent):
    m, _, counts = manager(agent)
    counts["run_tasks"] = 1
    agent.answer((400, {"error": {"Code": "AccessDeniedException"}}, 0))
    assert run(m.gate(5)) is False                                   # not raised: the start goes on
    state = m.state()
    assert state["unconfirmed_starts"] == 1 and state["protected"] is False
    assert state["last"]["call"] == "enable" and state["last"]["outcome"] == "refused"
    assert len(agent.seen) == 1                                      # one try for this start


def test_renewal_every_half_grant_and_retries_after_failures(agent):
    m, clock, counts = manager(agent)
    counts["admission_held"] = True
    agent.answer(on())
    run(m.gate(5))
    clock.now += 31 * 60                         # less than 30 minutes left: renewed
    agent.answer(on())
    run(m.check())
    assert agent.puts() == [ENABLE, ENABLE] and m.left() > 50 * 60
    clock.now += 31 * 60
    agent.answer(*[(500, {"error": {"Code": "ThrottlingException"}}, 0)] * 6)
    tried, seen = [], len(agent.seen)
    for _ in range(40):                          # 20 minutes in 30-second steps
        run(m.check())
        if len(agent.seen) > seen:
            tried.append(clock.now)
            seen = len(agent.seen)
        clock.now += 30
    assert [b - a for a, b in zip(tried, tried[1:])][:3] == [60, 120, 240]
    assert m.state()["left_seconds"] < 30 * 60  # the record shows the grant running out


def test_a_late_clear_is_found_by_the_minute_check_and_enabled_again(agent):
    m, clock, counts = manager(agent)
    counts["run_tasks"] = 1
    agent.answer(on())
    run(m.gate(5))
    clock.now += 60
    agent.answer(OFF, on())                      # an older clear landed: the read finds it off
    run(m.check())
    assert [method for method, _, _ in agent.seen] == ["PUT", "GET", "PUT"] and m.left() > 50 * 60


def test_an_unclear_clear_is_sent_again_when_nothing_is_wanted(agent):
    m, clock, counts = manager(agent, timeout=0.5)
    counts["run_tasks"] = 1
    agent.answer(on(), (200, {"error": {"Code": "RequestCanceled"}}, 0))
    run(m.gate(5))
    counts["run_tasks"] = 0

    async def clear():
        m.changed()
        await m.converge()

    run(clear())
    assert m.maybe_on and m.unclear_clears == 1 and m.left() == 0
    clock.now += 30
    run(m.check())
    assert len(agent.seen) == 2                  # it waits for the retry time
    clock.now += 31
    agent.answer(OFF)
    run(m.check())
    assert not m.maybe_on and agent.seen[-1][2] == CLEAR
    counts["run_tasks"] = 1                      # new work, enabled and confirmed: the old clear may still land,
    agent.answer(on())                           # so the report keeps it
    run(m.gate(5))
    assert m.left() > 0 and m.state()["unclear_clears"] == 1 and m.state()["unclear_clear_at"] is not None


def test_a_silent_agent_costs_one_start_its_wait_and_later_starts_go_on_at_once(agent):
    m, _, counts = manager(agent, timeout=0.5)
    counts["run_tasks"] = 1
    agent.answer(slow(on(), 2.0), slow(on(), 2.0), on())

    async def scenario():
        times = []
        for _ in range(3):
            began = time.monotonic()
            assert await m.gate(5) is False
            times.append(time.monotonic() - began)
            await m._call                         # the call this start waited for, or the retry it triggered
        assert await m.gate(5) is True            # the third call was confirmed: back to normal
        return times

    first, second, third = run(scenario())
    assert 0.4 < first < 1.5 and second < 0.1 and third < 0.1
    assert m.state()["unconfirmed_starts"] == 3 and not m.failing


def test_the_calls_run_on_their_own_worker_thread_not_the_shared_pool(agent):
    m, _, counts = manager(agent)
    counts["run_tasks"] = 1
    names, real = [], m.agent.set

    def recording(enable):
        names.append(threading.current_thread().name)
        return real(enable)

    m.agent.set = recording
    agent.answer(on())

    async def scenario():
        loop = asyncio.get_running_loop()
        blockers = [loop.run_in_executor(None, time.sleep, 1.0) for _ in range(64)]   # asyncio's pool, full
        began = time.monotonic()
        confirmed = await m.gate(5)
        took = time.monotonic() - began
        await asyncio.gather(*blockers)
        return confirmed, took

    confirmed, took = run(scenario())
    assert confirmed and took < 0.9 and names[0].startswith("task-protection")
