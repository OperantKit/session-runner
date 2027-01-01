"""Tests for phases without a schedule (habituation and the like) around the session."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from contingency import ScheduleBuilder
from contingency.errors import ScheduleStateError
from experiment_core import (
    InMemorySink,
    ReinforcementCountExit,
    ReinforcerStartEvent,
    ResponseEvent,
    TimeLimitExit,
)
from session_recorder import OklSink, read_log

from session_runner import SessionConfig, SessionRunner, tee

from .conftest import ManualClock

pytestmark = pytest.mark.unit


def make_runner(schedule, exit_condition=None, sink=None, clock=None) -> SessionRunner:
    return SessionRunner(
        SessionConfig(schedule=schedule, exit_condition=exit_condition),
        sink=sink if sink is not None else InMemorySink(),
        clock=clock or ManualClock(),
    )


def okl_sink(path: Path) -> OklSink:
    sink = OklSink(path)
    sink.write_header(session_name="demo", clock_type="ManualClock", session_start=0.0)
    return sink


def body(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").split("# ---\n", 1)[1].splitlines()


def concurrent():
    return ScheduleBuilder.concurrent({"c0": ScheduleBuilder.fr(2), "c1": ScheduleBuilder.fr(2)})


# --- The schedule does not see the responses of the phase ------------------


def test_fr1_does_not_reinforce_on_the_first_tick_after_habituation() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    runner.begin_phase("habituation", 0.0)
    runner.handle_response(1.0)
    runner.end_phase(5.0)
    runner.start(5.0)
    runner.handle_tick(5.1)
    assert not runner.is_reinforcing
    runner.handle_response(6.0)
    assert runner.is_reinforcing


def test_habituation_responses_do_not_count_toward_the_ratio() -> None:
    runner = make_runner(ScheduleBuilder.fr(3))
    runner.begin_phase("habituation", 0.0)
    runner.handle_response(1.0)
    runner.handle_response(2.0)
    runner.end_phase(5.0)
    runner.start(5.0)
    runner.handle_response(6.0)
    runner.handle_response(7.0)
    assert not runner.is_reinforcing
    assert runner.total_responses == 2
    runner.handle_response(8.0)
    assert runner.is_reinforcing


def test_time_limit_counts_from_start() -> None:
    runner = make_runner(ScheduleBuilder.ext(), TimeLimitExit(limit=10.0))
    runner.begin_phase("habituation", 0.0)
    runner.handle_response(1.0)
    runner.handle_tick(30.0)  # longer than the limit: still the habituation
    runner.end_phase(60.0)
    runner.start(60.0)
    runner.handle_tick(69.9)
    assert not runner.is_finished
    runner.handle_tick(70.0)
    assert runner.is_finished


def test_fi_interval_counts_from_start() -> None:
    runner = make_runner(ScheduleBuilder.fi(10.0))
    runner.begin_phase("habituation", 0.0)
    runner.handle_tick(30.0)
    runner.handle_response(31.0)
    runner.end_phase(60.0)
    runner.start(60.0)
    runner.handle_response(61.0)
    assert not runner.is_reinforcing
    runner.handle_response(70.5)
    assert runner.is_reinforcing


def test_fi_interval_counts_from_start_without_phases() -> None:
    runner = make_runner(ScheduleBuilder.fi(10.0))
    runner.start(60.0)
    runner.handle_response(60.5)
    assert not runner.is_reinforcing
    runner.handle_response(70.0)
    assert runner.is_reinforcing


SCHEDULES = {
    "FR 3": lambda: ScheduleBuilder.fr(3),
    "FI 10-s": lambda: ScheduleBuilder.fi(10.0),
    "VI 10-s": lambda: ScheduleBuilder.vi(10.0, seed=7),
    "FT 10-s": lambda: ScheduleBuilder.ft(10.0),
    "DRL 2-s": lambda: ScheduleBuilder.drl(2.0),
    "Conc(VI 10-s, FI 7-s)": lambda: ScheduleBuilder.concurrent(
        {"c0": ScheduleBuilder.vi(10.0, seed=7), "c1": ScheduleBuilder.fi(7.0)}
    ),
}


@pytest.mark.parametrize("name", SCHEDULES)
def test_a_session_after_a_phase_runs_as_one_that_starts_at_zero(name: str) -> None:
    """Same responses relative to ``start``: same reinforcers, 64 s later."""

    def reinforcers(start: float, habituation: bool) -> list[tuple[float, int | None]]:
        runner = make_runner(SCHEDULES[name]())
        if habituation:
            runner.begin_phase("habituation", 0.0)
            runner.handle_response(1.0)
            runner.end_phase(start)
        runner.start(start)
        for i in range(1, 400):
            t = start + i * 0.5
            if runner.is_reinforcing:
                runner.end_reinforcement(t)
            elif i % 5:
                runner.handle_tick(t)
            elif runner.component_responses:
                runner.handle_response_on(i // 60 % 2, t)
            else:
                runner.handle_response(t)
        starts = [e for e in runner.session.events if isinstance(e, ReinforcerStartEvent)]
        return [(e.timestamp - start, e.operandum) for e in starts]

    expected = reinforcers(0.0, habituation=False)
    assert len(expected) > 5
    assert reinforcers(64.0, habituation=True) == expected


# --- What is recorded ------------------------------------------------------


def test_log_holds_the_phases_and_what_ended_them(tmp_path: Path) -> None:
    path = tmp_path / "s.okl"
    runner = make_runner(ScheduleBuilder.fr(2), ReinforcementCountExit(count=1), okl_sink(path))
    runner.begin_phase("habituation", 0.0)
    runner.handle_response(12.5)
    runner.end_phase(60.0)
    runner.start(60.0, phase="training")
    runner.handle_response(61.0)
    runner.handle_response(62.0)
    runner.end_reinforcement(65.0)
    runner.begin_phase("post_session", 65.0)
    runner.handle_response(70.0)
    runner.end_phase(90.0, ended_by="time")

    assert body(path) == [
        "0.0\tphase_enter\thabituation\t-\t-\t-\t-",
        "12.5\tresponse\t1\t-\t-",
        "60.0\tphase_exit\thabituation\texperimenter",
        "60.0\tphase_enter\ttraining\t-\t-\t-\t-",
        "60.0\tstate_change\tIDLE\tRUNNING",
        "61.0\tresponse\t2\t-\t-",
        "62.0\tresponse\t3\t-\t-",
        "62.0\treinforcer_start\t1\t1.0\t-",
        "62.0\tstate_change\tRUNNING\tREINFORCING",
        "65.0\treinforcer_end\t1\t-",
        "65.0\tstate_change\tREINFORCING\tRUNNING",
        "65.0\tstate_change\tRUNNING\tFINISHED",
        "65.0\tphase_exit\ttraining\treinforcers",
        "65.0\tphase_enter\tpost_session\t-\t-\t-\t-",
        "70.0\tresponse\t4\t-\t-",
        "90.0\tphase_exit\tpost_session\ttime",
    ]
    markers = [(m.kind, m.label, m.ended_by) for m in read_log(path).phase_markers]
    assert markers == [
        ("enter", "habituation", None),
        ("exit", "habituation", "experimenter"),
        ("enter", "training", None),
        ("exit", "training", "reinforcers"),
        ("enter", "post_session", None),
        ("exit", "post_session", "time"),
    ]


def test_phases_count_their_own_responses() -> None:
    runner = make_runner(ScheduleBuilder.fr(1), ReinforcementCountExit(count=1))
    runner.begin_phase("habituation", 0.0)
    runner.handle_response(1.0)
    runner.handle_response(2.0)
    runner.end_phase(5.0)
    runner.start(5.0, phase="training")
    runner.handle_response(6.0)
    runner.end_reinforcement(7.0)
    runner.begin_phase("post_session", 7.0)
    runner.handle_response(8.0)
    assert [
        (p.label, p.start_time, p.end_time, p.ended_by, p.responses) for p in runner.phases
    ] == [
        ("habituation", 0.0, 5.0, "experimenter", 2),
        ("training", 5.0, 7.0, "reinforcers", 1),
        ("post_session", 7.0, None, None, 1),
    ]
    assert runner.total_responses == 1


def test_time_limit_closes_the_session_phase_when_the_session_finishes() -> None:
    runner = make_runner(ScheduleBuilder.ext(), TimeLimitExit(limit=10.0))
    runner.start(0.0, phase="extinction")
    runner.handle_response(12.5)  # past the limit: ends the session, is not recorded
    [phase] = runner.phases
    assert (phase.end_time, phase.ended_by, phase.responses) == (12.5, "time", 0)


def test_context_reaches_the_log(tmp_path: Path) -> None:
    path = tmp_path / "s.okl"
    runner = make_runner(ScheduleBuilder.fr(1), sink=okl_sink(path))
    runner.begin_phase("habituation", 0.0, context={"location": "chamber A"})
    runner.end_phase(1.0)
    runner.start(1.0, phase="training", context={"location": "chamber B"})
    enters = [m for m in read_log(path).phase_markers if m.kind == "enter"]
    assert [m.context["location"] for m in enters] == ["chamber A", "chamber B"]


def test_tee_forwards_phases_to_the_sinks_that_can_write_them(tmp_path: Path) -> None:
    path = tmp_path / "s.okl"
    memory = InMemorySink()
    runner = make_runner(ScheduleBuilder.fr(1), sink=tee(memory, okl_sink(path)))
    runner.begin_phase("habituation", 0.0)
    runner.handle_response(1.0, device_time=0.9)
    runner.end_phase(5.0)
    log = read_log(path)
    assert log.events == memory.events == [ResponseEvent(id=1, timestamp=1.0, device_time=0.9)]
    assert [m.kind for m in log.phase_markers] == ["enter", "exit"]


def test_concurrent_phase_records_the_operandum_without_counting_it() -> None:
    sink = InMemorySink()
    runner = make_runner(concurrent(), sink=sink)
    runner.begin_phase("habituation", 0.0)
    runner.handle_response_on(1, 1.0)
    runner.handle_response(2.0)  # legacy path: operandum 0
    with pytest.raises(IndexError, match=r"operandum -1 .*n_components=2"):
        runner.handle_response_on(-1, 3.0)
    runner.end_phase(5.0)
    assert [e.operandum for e in sink.events] == [1, 0]
    assert runner.phases[0].responses == 2
    assert runner.component_responses == [0, 0]
    runner.start(5.0)
    runner.handle_response_on(1, 6.0)
    assert not runner.is_reinforcing
    runner.handle_response_on(1, 7.0)
    assert runner.is_reinforcing
    [start] = [e for e in sink.events if isinstance(e, ReinforcerStartEvent)]
    assert start.operandum == 1


def test_phase_times_default_to_the_clock() -> None:
    clock = ManualClock()
    runner = make_runner(ScheduleBuilder.fr(1), clock=clock)
    runner.begin_phase("habituation")
    clock.advance(30.0)
    runner.end_phase()
    [phase] = runner.phases
    assert (phase.start_time, phase.end_time) == (0.0, 30.0)


# --- Calls out of order ----------------------------------------------------


def test_start_with_an_open_phase_is_an_error() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    runner.begin_phase("habituation", 0.0)
    with pytest.raises(RuntimeError, match="'habituation' is still open"):
        runner.start(5.0)
    assert runner.state_name == "IDLE"


def test_a_phase_cannot_begin_inside_another() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    runner.begin_phase("habituation", 0.0)
    with pytest.raises(RuntimeError, match="'habituation' is still open"):
        runner.begin_phase("lever_exposure", 1.0)
    assert [p.label for p in runner.phases] == ["habituation"]


def test_a_phase_without_a_schedule_cannot_begin_while_the_schedule_runs() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    runner.start(0.0)
    with pytest.raises(RuntimeError, match="session is RUNNING"):
        runner.begin_phase("habituation", 1.0)
    runner.handle_response(2.0)
    with pytest.raises(RuntimeError, match="session is REINFORCING"):
        runner.begin_phase("habituation", 3.0)
    assert runner.phases == []


def test_end_phase_needs_a_phase_begun_with_begin_phase() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    with pytest.raises(RuntimeError, match="no phase is open"):
        runner.end_phase(1.0)
    runner.start(2.0, phase="training")
    with pytest.raises(RuntimeError, match="'training' ends with the session"):
        runner.end_phase(3.0)
    assert runner.phases[0].end_time is None


def test_a_second_start_with_a_phase_is_an_error() -> None:
    runner = make_runner(ScheduleBuilder.fr(1), ReinforcementCountExit(count=1))
    runner.start(0.0, phase="training")
    runner.handle_response(1.0)
    runner.end_reinforcement(2.0)
    with pytest.raises(RuntimeError, match="session is FINISHED"):
        runner.start(3.0, phase="training")
    assert len(runner.phases) == 1


def test_context_without_a_phase_is_an_error() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    with pytest.raises(ValueError, match="context .*phase"):
        runner.start(0.0, context={"location": "chamber A"})
    assert runner.state_name == "IDLE"


# --- Failures and copies ---------------------------------------------------


def test_a_response_whose_write_failed_is_sent_before_the_phase_ends(tmp_path: Path) -> None:
    class FailsOnce(OklSink):
        failed = False

        def emit(self, event) -> None:
            if not self.failed:
                self.failed = True
                raise OSError("disk full")
            super().emit(event)

    path = tmp_path / "s.okl"
    sink = FailsOnce(path)
    sink.write_header(session_name="demo", clock_type="ManualClock", session_start=0.0)
    runner = make_runner(ScheduleBuilder.fr(1), sink=sink)
    runner.begin_phase("habituation", 0.0)
    with pytest.raises(OSError, match="disk full"):
        runner.handle_response(1.0)
    runner.end_phase(5.0)
    assert [line.split("\t")[1] for line in body(path)] == ["phase_enter", "response", "phase_exit"]
    assert runner.phases[0].responses == 1


def test_response_ids_follow_total_responses_after_a_rejected_operandum() -> None:
    runner = make_runner(concurrent())
    runner.start(0.0)
    with pytest.raises(IndexError):
        runner.handle_response_on(5, 1.0)
    runner.handle_response_on(0, 2.0)
    [response] = [e for e in runner.session.events if isinstance(e, ResponseEvent)]
    assert response.id == runner.total_responses


def test_a_session_after_a_phase_can_be_copied() -> None:
    runner = make_runner(ScheduleBuilder.fr(2))
    runner.begin_phase("habituation", 0.0)
    runner.end_phase(5.0)
    runner.start(5.0)
    session = copy.deepcopy(runner.session)
    session.update(6.0, 1)
    session.update(7.0, 2)
    assert session.reinforcement_count == 1
    assert runner.reinforcement_count == 0


# --- Time that runs backward ------------------------------------------------


def test_time_in_phases_may_not_run_backward() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    runner.begin_phase("habituation", 10.0)
    runner.handle_response(12.0)
    for call in (
        lambda: runner.handle_response(11.0),
        lambda: runner.handle_tick(11.0),
        lambda: runner.end_phase(11.0),
    ):
        with pytest.raises(ScheduleStateError, match="time ran backward"):
            call()
    [phase] = runner.phases
    assert (phase.responses, phase.end_time) == (1, None)
    runner.end_phase(20.0)
    for call in (
        lambda: runner.begin_phase("again", 19.0),
        lambda: runner.start(19.0),
        lambda: runner.start(19.0, phase="training"),
    ):
        with pytest.raises(ScheduleStateError, match="time ran backward"):
            call()
    assert len(runner.phases) == 1
    assert runner.state_name == "IDLE"
    runner.start(20.0)
    assert runner.last_time == 20.0


def test_a_call_rejected_before_start_does_not_move_the_time() -> None:
    runner = make_runner(ScheduleBuilder.fr(1))
    runner.begin_phase("habituation", 0.0)
    runner.end_phase(5.0)
    with pytest.raises(RuntimeError, match="has not started"):
        runner.handle_response(9.0)
    runner.start(5.0)
