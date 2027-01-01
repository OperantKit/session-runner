"""Manual session driver.

:class:`SessionRunner` wraps :class:`experiment_core.Session` and
exposes a small callback-style API (``start``, ``handle_response``,
``handle_response_on``, ``handle_tick``, ``end_reinforcement``) for
arbitrary input sources (GUI, test harness, hardware loop, simulator).

Responses can also be recorded outside the schedule, in phases such as
a habituation period: see :meth:`SessionRunner.begin_phase`.

Every event the underlying :class:`~experiment_core.session.Session`
produces is mirrored to a downstream
:class:`~experiment_core.EventSink`. Multiple sinks are supported
via :func:`tee`.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from contingency.errors import ScheduleStateError
from experiment_core import (
    EventSink,
    InMemorySink,
    ReinforcementCountExit,
    ResponseEvent,
    Session,
    SessionEvent,
    SessionState,
    TimeLimitExit,
)

from .config import SessionConfig

# Two times this close count as equal, as they do for the schedules.
_TIME_TOLERANCE = 1e-9


def tee(*sinks: EventSink) -> EventSink:
    """Combine N sinks into a single :class:`EventSink`.

    Useful for running the same session against an in-memory sink
    (for assertions) and an OKL v1 sink (for persistence). Phase
    boundaries go to the sinks that can write them (see
    :meth:`SessionRunner.begin_phase`).
    """

    class _Tee:
        def emit(self, event: SessionEvent) -> None:
            for s in sinks:
                s.emit(event)

        def write_phase_enter(self, **fields: Any) -> None:
            for s in sinks:
                _write_phase(s, "write_phase_enter", fields)

        def write_phase_exit(self, **fields: Any) -> None:
            for s in sinks:
                _write_phase(s, "write_phase_exit", fields)

    return _Tee()


def _write_phase(sink: EventSink, method: str, fields: dict[str, Any]) -> None:
    """Call ``sink.write_phase_enter`` or ``write_phase_exit`` if the sink has it.

    Phase boundaries are not :data:`~experiment_core.SessionEvent`
    instances, so a sink that only has ``emit`` cannot receive them.
    """
    write = getattr(sink, method, None)
    if write is not None:
        write(**fields)


@dataclass
class PhaseSpan:
    """One phase of a recording, as kept in :attr:`SessionRunner.phases`.

    ``end_time`` and ``ended_by`` are ``None`` while the phase is open.
    ``responses`` counts the responses recorded during the phase.
    """

    label: str
    start_time: float
    end_time: float | None = None
    ended_by: str | None = None
    responses: int = 0


class SessionRunner:
    """Manual session driver.

    Callers advance the session by invoking :meth:`handle_response`
    (single-component), :meth:`handle_response_on` (concurrent), or
    :meth:`handle_tick` (time-based). Every produced
    :class:`~experiment_core.events.SessionEvent` is forwarded to
    ``sink``.

    If no sink is supplied the runner attaches an
    :class:`~experiment_core.InMemorySink`, accessible via
    :attr:`sink`.

    ``total_responses`` and ``component_responses`` count the responses of
    the session. Responses in a phase without a schedule are counted in
    :attr:`phases` instead; response ids run on through both.

    Outside a phase, a response or a tick before :meth:`start` raises
    :class:`RuntimeError`, and a response after the session has finished
    is ignored: it is neither recorded nor counted.

    Until the session is finished, a time before that of an earlier call
    raises :class:`~contingency.errors.ScheduleStateError`. The rejected
    call changes neither the counts nor the state nor the record.
    """

    def __init__(
        self,
        config: SessionConfig,
        sink: EventSink | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if config.schedule is None:
            raise ValueError("SessionConfig.schedule is required")
        self.config = config
        self.sink: EventSink = sink if sink is not None else InMemorySink()
        self._clock = clock
        self._mirrored_count = 0
        # Latest time of an accepted call; ``None`` before the first phase or the start.
        self._last_time: float | None = None

        self.session = Session(
            schedule=config.schedule,
            exit_condition=config.exit_condition,
        )
        self.total_responses = 0
        # Per-operandum response counts. Non-empty only for concurrent schedules.
        self.component_responses: list[int] = (
            [0] * len(self.session._concurrent_component_keys)
            if self.session._is_concurrent
            else []
        )
        #: Every phase so far, in order; the last one may still be open.
        self.phases: list[PhaseSpan] = []
        self._session_phase: PhaseSpan | None = None
        self._last_response_id = 0
        # Responses made outside the schedule that the sink has not taken yet.
        self._unsent: list[ResponseEvent] = []

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    def begin_phase(
        self,
        label: str,
        timestamp: float | None = None,
        *,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Begin a phase without a schedule, such as a habituation period.

        Until :meth:`end_phase`, responses are recorded but the schedule
        does not see them: they produce no reinforcer, count toward no
        response requirement, and time in the phase counts toward no
        interval or time limit. Such a phase comes before :meth:`start` or
        after the session has finished; for the phase the session itself
        belongs to, pass ``phase`` to :meth:`start`.

        The boundary goes to sinks that have ``write_phase_enter`` and
        ``write_phase_exit``, such as :class:`session_recorder.OklSink`.
        ``context`` is passed on to them.

        Raises :class:`RuntimeError` while another phase is open or the
        schedule is running.
        """
        self._require_no_open_phase()
        if self._schedule_is_running:
            raise RuntimeError(
                f"cannot begin phase {label!r}: the session is {self.state_name}, "
                "and a phase without a schedule lies before or after it"
            )
        if timestamp is None:
            timestamp = self._clock()
        self._set_time(timestamp)
        self._enter_phase(label, timestamp, context)

    def end_phase(self, timestamp: float | None = None, *, ended_by: str = "experimenter") -> None:
        """End the phase begun with :meth:`begin_phase`.

        ``ended_by`` records what ended it: ``"experimenter"`` (an
        operation by the person running the session), ``"time"`` or
        ``"responses"`` (a duration or a count that the calling code
        checks), or another word for any other reason.

        Raises :class:`RuntimeError` if no such phase is open.
        """
        phase = self._open_phase
        if phase is None:
            raise RuntimeError("no phase is open")
        if phase is self._session_phase:
            raise RuntimeError(f"phase {phase.label!r} ends with the session")
        if timestamp is None:
            timestamp = self._clock()
        self._advance_time(timestamp)
        self._sync_events()
        self._exit_phase(phase, timestamp, ended_by)

    def start(
        self,
        start_time: float | None = None,
        *,
        phase: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Begin the session.

        With ``phase``, the session is recorded as a phase of that label.
        It ends when the session finishes, and what ended it is taken from
        the exit condition (``"reinforcers"`` or ``"time"``). ``context``
        is as in :meth:`begin_phase`.

        Raises :class:`RuntimeError` if the session has already started
        (a runner runs one session) or while a phase begun with
        :meth:`begin_phase` is still open, and :class:`ValueError` for a
        ``context`` without a ``phase``.

        Calls the underlying :meth:`Session.start` and forwards any
        emitted events to the sink. The companion ``session_meta``
        header record (if desired) is the writer's concern, not the
        runner's — see :meth:`session_recorder.OklSink.write_header`.
        """
        if context is not None and phase is None:
            raise ValueError("context describes a phase; pass phase as well")
        if self.session.state != SessionState.IDLE:
            raise RuntimeError(
                f"cannot start again: the session is {self.state_name}, "
                "and a runner runs one session"
            )
        self._require_no_open_phase()
        if start_time is None:
            start_time = self._clock()
        self._set_time(start_time)
        if phase is not None:
            self._session_phase = self._enter_phase(phase, start_time, context)
        self.session.start(start_time)
        self._sync_events()

    def handle_response(self, timestamp: float, *, device_time: float | None = None) -> None:
        """Record a response on the (implicit) single operandum.

        ``timestamp`` is the session time and drives the schedule.
        ``device_time`` is the apparatus's own stamp for the response;
        it is stored on the :class:`~experiment_core.ResponseEvent`
        for the record and does not affect the schedule.

        For concurrent schedules the response is routed to operandum
        ``0`` as a legacy single-operandum fallback. New code should
        prefer :meth:`handle_response_on`.

        Under a :class:`~experiment_core.TimeLimitExit`, a response at or
        after the limit is not recorded: it ends the session at its
        timestamp instead (see :meth:`_ends_by_time_limit`).

        In a phase begun with :meth:`begin_phase` the response is only
        recorded. Outside such a phase, a response before :meth:`start`
        raises :class:`RuntimeError`, and one after the session has
        finished is ignored.
        """
        operandum = 0 if self.session._is_concurrent else None
        if self._handle_outside_session("handle_response", operandum, timestamp, device_time):
            return
        self._advance_time(timestamp)
        if self._ends_by_time_limit(timestamp):
            return
        self.total_responses += 1
        self.session.events.append(self._new_response(operandum, timestamp, device_time))
        if self.session._is_concurrent:
            self.component_responses[0] += 1
            self.session.handle_response_on(0, timestamp)
        else:
            self.session.update(timestamp, self.total_responses)
        self._sync_events()

    def handle_response_on(
        self, operandum: int, timestamp: float, *, device_time: float | None = None
    ) -> None:
        """Record a response on a specific operandum (concurrent only).

        ``device_time`` has the same meaning as in :meth:`handle_response`.
        Responses past a time limit, in a phase without a schedule, before
        :meth:`start`, and after the session are treated as in
        :meth:`handle_response`.

        Raises :class:`IndexError`, recording and counting nothing, if the
        schedule has no such operandum.
        """
        if not self.session._is_concurrent:
            raise ValueError(
                "handle_response_on requires a concurrent schedule; "
                "use handle_response() for single-component sessions."
            )
        n_components = len(self.component_responses)
        if not 0 <= operandum < n_components:
            raise IndexError(f"operandum {operandum} out of range (n_components={n_components})")
        if self._handle_outside_session("handle_response_on", operandum, timestamp, device_time):
            return
        self._advance_time(timestamp)
        if self._ends_by_time_limit(timestamp):
            return
        self.total_responses += 1
        response = self._new_response(operandum, timestamp, device_time)
        self.component_responses[operandum] += 1
        self.session.events.append(response)
        self.session.handle_response_on(operandum, timestamp)
        self._sync_events()

    def handle_tick(self, timestamp: float) -> None:
        """Advance the session by a pure time tick (no new response).

        Required for time-based schedules (FI, VI, FT, VT, DRO) and
        for time-limit exit conditions to fire. In a phase without a
        schedule, and after the session has finished, a tick does nothing;
        before :meth:`start` and outside a phase it raises
        :class:`RuntimeError`.
        """
        if self._open_phase is None:
            self._require_started("handle_tick")
        self._advance_time(timestamp)
        self.session.update(timestamp, self.total_responses)
        self._sync_events()

    def end_reinforcement(self, timestamp: float) -> None:
        """Conclude the pending reinforcer delivery."""
        self._advance_time(timestamp)
        self.session.end_reinforcement(timestamp)
        self._sync_events()

    # ------------------------------------------------------------------
    # Internal bookkeeping
    # ------------------------------------------------------------------

    def _advance_time(self, timestamp: float) -> None:
        """Reject a time that runs backward, before anything is changed."""
        if self._last_time is None or self.session.state == SessionState.FINISHED:
            return
        # Written so that NaN is rejected as well.
        if not timestamp >= self._last_time - _TIME_TOLERANCE:
            raise ScheduleStateError(
                f"time ran backward: {timestamp} is before {self._last_time}; nothing was recorded"
            )
        self._last_time = max(self._last_time, timestamp)

    def _set_time(self, timestamp: float) -> None:
        """Like :meth:`_advance_time`, for the calls that may be the first."""
        self._advance_time(timestamp)
        if self._last_time is None:
            self._last_time = timestamp

    @property
    def _open_phase(self) -> PhaseSpan | None:
        if self.phases and self.phases[-1].end_time is None:
            return self.phases[-1]
        return None

    @property
    def _schedule_is_running(self) -> bool:
        return self.session.state not in (SessionState.IDLE, SessionState.FINISHED)

    def _require_no_open_phase(self) -> None:
        phase = self._open_phase
        if phase is not None:
            raise RuntimeError(f"phase {phase.label!r} is still open; end it first")

    def _enter_phase(
        self, label: str, timestamp: float, context: dict[str, Any] | None
    ) -> PhaseSpan:
        fields = {"timestamp": timestamp, "label": label, "context": context}
        _write_phase(self.sink, "write_phase_enter", fields)
        phase = PhaseSpan(label=label, start_time=timestamp)
        self.phases.append(phase)
        return phase

    def _exit_phase(self, phase: PhaseSpan, timestamp: float, ended_by: str | None) -> None:
        fields = {"timestamp": timestamp, "label": phase.label, "ended_by": ended_by}
        _write_phase(self.sink, "write_phase_exit", fields)
        phase.end_time = timestamp
        phase.ended_by = ended_by

    def _new_response(
        self, operandum: int | None, timestamp: float, device_time: float | None
    ) -> ResponseEvent:
        """Number a response and count it in the open phase, if any."""
        self._last_response_id += 1
        if self._open_phase is not None:
            self._open_phase.responses += 1
        return ResponseEvent(
            id=self._last_response_id,
            timestamp=timestamp,
            operandum=operandum,
            device_time=device_time,
        )

    def _require_started(self, call: str) -> None:
        if self.session.state == SessionState.IDLE:
            raise RuntimeError(
                f"{call}() was called, but the session has not started: call start() first. "
                "To record responses before the session, such as during habituation, "
                "begin a phase with begin_phase()."
            )

    def _handle_outside_session(
        self, call: str, operandum: int | None, timestamp: float, device_time: float | None
    ) -> bool:
        """Deal with a response that is not part of a running session.

        In a phase without a schedule the response goes to the sink and
        not to the session, whose clock and counts start at :meth:`start`.
        Outside a phase, one before :meth:`start` is an error of the
        calling code, and one after the session has finished is dropped,
        because an apparatus keeps reporting responses then.

        Returns ``False``, doing nothing, when the session is running.
        """
        if self._open_phase is None or self._open_phase is self._session_phase:
            self._require_started(call)
            if not self.is_finished:
                return False
            self._sync_events()
            return True
        self._advance_time(timestamp)
        self._unsent.append(self._new_response(operandum, timestamp, device_time))
        self._sync_events()
        return True

    def _ends_by_time_limit(self, timestamp: float) -> bool:
        """End the session if a response at ``timestamp`` is past the time limit.

        A response is only seen when it happens, so with no tick at the
        limit itself the first response after it is the first chance to
        notice that the session is over. That response falls outside the
        session and is not recorded.

        Returns ``True`` when the response must be dropped: the session
        is (now) finished and ``timestamp`` is at or after the limit.
        While a reinforcer is being delivered the session keeps going
        until :meth:`end_reinforcement`, so responses then are recorded
        as before.
        """
        limit = self.config.exit_condition
        start = self.session.start_time
        if not isinstance(limit, TimeLimitExit) or start is None:
            return False
        if timestamp - start < limit.limit:
            return False
        if self.session.state == SessionState.RUNNING:
            # No new response: the exit check runs before any schedule step.
            self.session.update(timestamp, self.session.observation.total_responses)
            self._sync_events()
        return self.session.state == SessionState.FINISHED

    def _sync_events(self) -> None:
        """Forward any new session events to the sink, then close a finished session's phase."""
        while self._unsent:
            self.sink.emit(self._unsent[0])
            del self._unsent[0]
        while self._mirrored_count < len(self.session.events):
            event = self.session.events[self._mirrored_count]
            self.sink.emit(event)
            self._mirrored_count += 1
        phase = self._session_phase
        if phase is not None and phase.end_time is None and self.is_finished:
            exit_condition = self.config.exit_condition
            ended_by = None
            if isinstance(exit_condition, ReinforcementCountExit):
                ended_by = "reinforcers"
            elif isinstance(exit_condition, TimeLimitExit):
                ended_by = "time"
            # The change to FINISHED is the last event of the session.
            self._exit_phase(phase, self.session.events[-1].timestamp, ended_by)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    @property
    def is_finished(self) -> bool:
        return self.session.state == SessionState.FINISHED

    @property
    def is_reinforcing(self) -> bool:
        return self.session.state == SessionState.REINFORCING

    @property
    def last_time(self) -> float | None:
        """Latest time of an accepted call; ``None`` before the first phase or the start."""
        return self._last_time

    @property
    def reinforcement_count(self) -> int:
        """Forwards :attr:`Session.reinforcement_count` for observers."""
        return self.session.reinforcement_count

    @property
    def state_name(self) -> str:
        """Forwards :attr:`Session.state.name` for observers."""
        return self.session.state.name

    @property
    def session_metadata(self) -> dict[str, Any]:
        """Convenience: the metadata dict from the attached config."""
        return dict(self.config.metadata)
