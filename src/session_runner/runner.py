"""Manual session driver.

:class:`SessionRunner` wraps :class:`experiment_core.Session` and
exposes a small callback-style API (``start``, ``handle_response``,
``handle_response_on``, ``handle_tick``, ``end_reinforcement``) for
arbitrary input sources (GUI, test harness, hardware loop, simulator).

Every event the underlying :class:`~experiment_core.session.Session`
produces is mirrored to a downstream
:class:`~experiment_core.EventSink`. Multiple sinks are supported
via :func:`tee`.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from contingency.errors import ScheduleStateError
from experiment_core import (
    EventSink,
    InMemorySink,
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
    (for assertions) and an OKL v1 sink (for persistence).
    """

    class _Tee:
        def emit(self, event: SessionEvent) -> None:
            for s in sinks:
                s.emit(event)

    return _Tee()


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
        # Latest time of an accepted call; ``None`` before the start.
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

    # ------------------------------------------------------------------
    # Session lifecycle
    # ------------------------------------------------------------------

    def start(self, start_time: float | None = None) -> None:
        """Begin the session.

        Calls the underlying :meth:`Session.start` and forwards any
        emitted events to the sink. The companion ``session_meta``
        header record (if desired) is the writer's concern, not the
        runner's — see :meth:`session_recorder.OklSink.write_header`.
        """
        if start_time is None:
            start_time = self._clock()
        if self.session.state == SessionState.IDLE:
            self._last_time = start_time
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
        """
        self._advance_time(timestamp)
        if self._ends_by_time_limit(timestamp):
            return
        self.total_responses += 1
        operandum = 0 if self.session._is_concurrent else None
        self.session.events.append(
            ResponseEvent(
                id=self.total_responses,
                timestamp=timestamp,
                operandum=operandum,
                device_time=device_time,
            )
        )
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
        A response at or after a time limit is not recorded, as in
        :meth:`handle_response`. An ``operandum`` that the schedule does
        not have raises :class:`IndexError` and is not recorded either.
        """
        if not self.session._is_concurrent:
            raise ValueError(
                "handle_response_on requires a concurrent schedule; "
                "use handle_response() for single-component sessions."
            )
        n_components = len(self.component_responses)
        if not 0 <= operandum < n_components:
            raise IndexError(f"operandum {operandum} out of range (n_components={n_components})")
        self._advance_time(timestamp)
        if self._ends_by_time_limit(timestamp):
            return
        self.total_responses += 1
        self.component_responses[operandum] += 1
        self.session.events.append(
            ResponseEvent(
                id=self.total_responses,
                timestamp=timestamp,
                operandum=operandum,
                device_time=device_time,
            )
        )
        self.session.handle_response_on(operandum, timestamp)
        self._sync_events()

    def handle_tick(self, timestamp: float) -> None:
        """Advance the session by a pure time tick (no new response).

        Required for time-based schedules (FI, VI, FT, VT, DRO) and
        for time-limit exit conditions to fire.
        """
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
        """Forward any new session events to the sink."""
        while self._mirrored_count < len(self.session.events):
            event = self.session.events[self._mirrored_count]
            self.sink.emit(event)
            self._mirrored_count += 1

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
        """Latest time of an accepted call; ``None`` before the start."""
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
