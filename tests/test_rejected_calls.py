"""A call that raises leaves the counts, the state and the record unchanged."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from contingency import ScheduleBuilder
from contingency.errors import ScheduleStateError
from experiment_core import InMemorySink

from session_runner import SessionConfig, SessionRunner


def _runner(schedule: object) -> tuple[SessionRunner, InMemorySink]:
    sink = InMemorySink()
    runner = SessionRunner(SessionConfig(name="t", schedule=schedule), sink=sink)
    runner.start(start_time=10.0)
    return runner, sink


def _single() -> tuple[SessionRunner, InMemorySink]:
    return _runner(ScheduleBuilder.fr(3))


def _concurrent() -> tuple[SessionRunner, InMemorySink]:
    return _runner(
        ScheduleBuilder.concurrent({"a": ScheduleBuilder.fr(3), "b": ScheduleBuilder.fr(3)})
    )


def _snapshot(runner: SessionRunner, sink: InMemorySink) -> tuple[object, ...]:
    return (
        runner.total_responses,
        list(runner.component_responses),
        runner.state_name,
        runner.reinforcement_count,
        len(runner.session.events),
        len(sink.events),
    )


CALLS: dict[str, Callable[[SessionRunner, float], None]] = {
    "response": lambda r, t: r.handle_response(t),
    "tick": lambda r, t: r.handle_tick(t),
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
@pytest.mark.parametrize("make", [_single, _concurrent])
@pytest.mark.parametrize("bad", [11.0, 9.0, float("nan")])
def test_a_backward_time_changes_nothing(
    make: Callable[[], tuple[SessionRunner, InMemorySink]],
    call: Callable[[SessionRunner, float], None],
    bad: float,
) -> None:
    runner, sink = make()
    runner.handle_response(12.0)
    before = _snapshot(runner, sink)
    with pytest.raises(ScheduleStateError, match="backward"):
        call(runner, bad)
    assert _snapshot(runner, sink) == before
    # The session goes on as if the call had not been made.
    runner.handle_response(12.0)
    runner.handle_response(13.0)
    assert runner.is_reinforcing
    assert runner.total_responses == 3


def test_a_backward_time_on_an_operandum_changes_nothing() -> None:
    runner, sink = _concurrent()
    runner.handle_response_on(1, 12.0)
    before = _snapshot(runner, sink)
    with pytest.raises(ScheduleStateError, match="backward"):
        runner.handle_response_on(1, 11.0)
    assert _snapshot(runner, sink) == before


def test_a_response_before_the_start_time_is_rejected() -> None:
    runner, sink = _single()
    before = _snapshot(runner, sink)
    with pytest.raises(ScheduleStateError, match="backward"):
        runner.handle_response(9.0)
    assert _snapshot(runner, sink) == before


@pytest.mark.parametrize("call", ["response", "tick", "end"])
def test_a_backward_time_during_reinforcement_changes_nothing(call: str) -> None:
    runner, sink = _runner(ScheduleBuilder.fr(1))
    runner.handle_response(12.0)
    assert runner.is_reinforcing
    before = _snapshot(runner, sink)
    with pytest.raises(ScheduleStateError, match="backward"):
        if call == "end":
            runner.end_reinforcement(11.0)
        else:
            CALLS[call](runner, 11.0)
    assert _snapshot(runner, sink) == before
    runner.end_reinforcement(15.0)
    assert not runner.is_reinforcing


@pytest.mark.parametrize("operandum", [2, -1])
def test_an_operandum_out_of_range_changes_nothing(operandum: int) -> None:
    runner, sink = _concurrent()
    before = _snapshot(runner, sink)
    with pytest.raises(IndexError, match=rf"operandum {operandum} out of range"):
        runner.handle_response_on(operandum, 12.0)
    assert _snapshot(runner, sink) == before


def test_equal_times_are_accepted() -> None:
    runner, _ = _single()
    for _ in range(3):
        runner.handle_response(10.0)
    assert runner.is_reinforcing
