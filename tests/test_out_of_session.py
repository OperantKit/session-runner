"""Tests for calls outside the session, and for operanda the schedule does not have."""

from __future__ import annotations

import pytest
from contingency import ScheduleBuilder
from experiment_core import InMemorySink, ReinforcementCountExit, ResponseEvent, TimeLimitExit

from session_runner import SessionConfig, SessionRunner

pytestmark = pytest.mark.unit


def make_runner(schedule, exit_condition=None) -> SessionRunner:
    return SessionRunner(
        SessionConfig(schedule=schedule, exit_condition=exit_condition), sink=InMemorySink()
    )


def concurrent():
    return ScheduleBuilder.concurrent({"c0": ScheduleBuilder.fr(3), "c1": ScheduleBuilder.fr(5)})


def snapshot(runner: SessionRunner) -> tuple:
    """Everything a rejected or ignored call must leave as it was."""
    return (
        runner.state_name,
        runner.total_responses,
        list(runner.component_responses),
        runner.reinforcement_count,
        list(runner.session.events),
        list(runner.sink.events),
        [(p.label, p.end_time, p.responses) for p in runner.phases],
    )


def finished(schedule) -> SessionRunner:
    """A runner whose session one reinforcer has ended, at 5.0."""
    runner = make_runner(schedule, ReinforcementCountExit(count=1))
    runner.start(0.0)
    for t in (1.0, 2.0, 3.0):
        runner.handle_response(t)
    runner.end_reinforcement(5.0)
    assert runner.is_finished
    return runner


# --- Before start ----------------------------------------------------------

BEFORE_START = {
    "handle_response": lambda r: r.handle_response(1.0),
    "handle_response_on": lambda r: r.handle_response_on(1, 1.0),
    "handle_tick": lambda r: r.handle_tick(1.0),
}


@pytest.mark.parametrize("name", BEFORE_START)
def test_a_call_before_start_is_an_error_that_names_start_and_begin_phase(name: str) -> None:
    runner = make_runner(concurrent())
    before = snapshot(runner)
    with pytest.raises(RuntimeError, match=rf"{name}.*start\(\).*begin_phase\(\)"):
        BEFORE_START[name](runner)
    assert snapshot(runner) == before


def test_a_response_between_a_phase_and_start_is_an_error() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    runner.begin_phase("habituation", 0.0)
    runner.handle_response(1.0)
    runner.end_phase(5.0)
    before = snapshot(runner)
    with pytest.raises(RuntimeError, match="has not started"):
        runner.handle_response(6.0)
    assert snapshot(runner) == before


def test_a_rejected_response_does_not_reach_the_session_that_follows() -> None:
    runner = make_runner(ScheduleBuilder.fr(1), TimeLimitExit(limit=10.0))
    with pytest.raises(RuntimeError):
        runner.handle_response(1.0)
    runner.start(5.0)
    runner.handle_tick(5.1)
    assert not runner.is_reinforcing
    runner.handle_tick(14.9)
    assert not runner.is_finished
    runner.handle_response(14.95)
    [response] = [e for e in runner.sink.events if isinstance(e, ResponseEvent)]
    assert response.id == 1


def test_ticks_in_an_open_phase_are_allowed() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    runner.begin_phase("habituation", 0.0)
    before = snapshot(runner)
    runner.handle_tick(1.0)
    assert snapshot(runner) == before


# --- After the session has finished ----------------------------------------


def test_a_response_after_a_reinforcer_count_exit_is_not_recorded() -> None:
    runner = finished(ScheduleBuilder.fr(3))
    before = snapshot(runner)
    runner.handle_response(6.0)
    runner.handle_tick(7.0)
    assert snapshot(runner) == before


def test_a_concurrent_response_after_the_session_is_not_recorded() -> None:
    runner = finished(concurrent())
    before = snapshot(runner)
    runner.handle_response_on(1, 6.0)
    runner.handle_response(7.0)
    assert snapshot(runner) == before


def test_a_dropped_response_uses_no_id_and_a_phase_records_again() -> None:
    runner = finished(ScheduleBuilder.fr(3))
    runner.handle_response(6.0)
    runner.begin_phase("post_session", 7.0)
    runner.handle_response(8.0)
    runner.end_phase(9.0)
    runner.handle_response(10.0)
    responses = [e for e in runner.sink.events if isinstance(e, ResponseEvent)]
    assert [(r.id, r.timestamp) for r in responses] == [(1, 1.0), (2, 2.0), (3, 3.0), (4, 8.0)]
    assert runner.total_responses == 3


# --- A second start --------------------------------------------------------


def test_a_second_start_is_an_error_in_every_state() -> None:
    runner = make_runner(ScheduleBuilder.fr(1), ReinforcementCountExit(count=1))
    runner.start(0.0)
    states = []

    def start_again(t: float) -> None:
        before = snapshot(runner)
        with pytest.raises(RuntimeError, match=f"the session is {runner.state_name}"):
            runner.start(t)
        assert snapshot(runner) == before
        states.append(runner.state_name)

    start_again(0.5)
    runner.handle_response(1.0)
    start_again(1.5)
    runner.end_reinforcement(2.0)
    start_again(2.5)
    assert states == ["RUNNING", "REINFORCING", "FINISHED"]


# --- An operandum the schedule does not have -------------------------------


@pytest.mark.parametrize("operandum", [-1, 2])
def test_an_operandum_out_of_range_changes_nothing(operandum: int) -> None:
    runner = make_runner(concurrent())
    runner.start(0.0)
    runner.handle_response_on(1, 1.0)
    before = snapshot(runner)
    with pytest.raises(IndexError, match=rf"operandum {operandum} out of range .*n_components=2"):
        runner.handle_response_on(operandum, 2.0)
    assert snapshot(runner) == before
    runner.handle_response_on(0, 3.0)
    responses = [e for e in runner.sink.events if isinstance(e, ResponseEvent)]
    assert [(r.id, r.operandum) for r in responses] == [(1, 1), (2, 0)]
    assert runner.component_responses == [1, 1]


@pytest.mark.parametrize("operandum", [-1, 2])
def test_an_operandum_out_of_range_past_the_time_limit_does_not_end_the_session(
    operandum: int,
) -> None:
    runner = make_runner(concurrent(), TimeLimitExit(limit=10.0))
    runner.start(0.0)
    before = snapshot(runner)
    with pytest.raises(IndexError, match=rf"operandum {operandum} out of range"):
        runner.handle_response_on(operandum, 12.0)
    assert snapshot(runner) == before


# --- A sink that fails as the session finishes -----------------------------


def test_a_response_is_dropped_when_closing_the_session_phase_had_failed() -> None:
    class FailsToCloseOnce(InMemorySink):
        closed: list[float]

        def write_phase_enter(self, **fields) -> None:
            self.closed = []
            self.failed = False

        def write_phase_exit(self, *, timestamp: float, **fields) -> None:
            if not self.failed:
                self.failed = True
                raise OSError("disk full")
            self.closed.append(timestamp)

    sink = FailsToCloseOnce()
    config = SessionConfig(
        schedule=ScheduleBuilder.fr(1), exit_condition=ReinforcementCountExit(count=1)
    )
    runner = SessionRunner(config, sink=sink)
    runner.start(0.0, phase="training")
    runner.handle_response(1.0)
    with pytest.raises(OSError, match="disk full"):
        runner.end_reinforcement(2.0)
    runner.handle_response(3.0)
    assert runner.total_responses == 1
    assert [e.timestamp for e in sink.events if isinstance(e, ResponseEvent)] == [1.0]
    assert sink.closed == [2.0]
