"""Continue a session that stopped partway from its OKL file.

The counters, intervals and random numbers of a schedule are not in an
OKL file, but they follow from the schedule and the responses. The header
therefore holds the schedule as it was before the session
(:func:`resume_metadata`), and :func:`resume_session` runs the recorded
responses and reinforcer ends through a new session. What that session
produces must be what the file holds; whatever it produces beyond that is
what the stop kept from being written.

The file of the stopped session is only read. The rest goes to a second
file whose header names the first: ``resume.of`` is its path relative to
the second, and ``resume.body_sha256`` the hash of its body.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from contingency.errors import ContingencyError
from contingency.schedules.interval import VI
from contingency.schedules.ratio import FR
from experiment_core import (
    EventSink,
    ExitCondition,
    InMemorySink,
    ReinforcementCountExit,
    ReinforcerEndEvent,
    ReinforcerStartEvent,
    ResponseEvent,
    SessionEvent,
    SessionState,
    StateChangeEvent,
    TimeLimitExit,
)
from session_recorder import (
    OklSink,
    SessionLog,
    installed_versions,
    provenance,
    read_log,
    read_provenance,
)
from session_recorder.format import CANONICAL_CODEBOOK, HEADER_TERMINATOR, Field, parse_header

from .config import SessionConfig
from .runner import SessionRunner, tee

KEY_SCHEDULE = "resume.schedule"
KEY_EXIT_REINFORCERS = "resume.exit_reinforcers"
KEY_EXIT_TIME = "resume.exit_time"
KEY_OF = "resume.of"
KEY_HASH = "resume.body_sha256"

# The events a SessionRunner produces. A log may hold others beside them.
_RUNNER_EVENTS = (ResponseEvent, ReinforcerStartEvent, ReinforcerEndEvent, StateChangeEvent)


class ResumeError(ValueError):
    """The session cannot be continued from this log."""


def resume_metadata(config: SessionConfig) -> dict[str, Any]:
    """The header metadata that :func:`resume_session` needs.

    Call it before the session starts and put the result into the
    ``metadata`` of :meth:`session_recorder.OklSink.write_header`. It
    holds the schedule, with the seed an unseeded ``VI`` drew, and the
    exit condition.

    Raises :class:`ResumeError` for a schedule other than ``FR`` and
    ``VI``, and for one that has already been stepped.
    """
    schedule = config.schedule
    if not isinstance(schedule, FR | VI):
        raise ResumeError(
            f"only sessions under FR and VI can be resumed, not under {type(schedule).__name__}"
        )
    if not hasattr(schedule, "state"):
        raise ResumeError("the installed contingency-py cannot save the state of a schedule")
    state = schedule.state()
    if state["steps"]:
        raise ResumeError("resume_metadata must be called before the session starts")
    metadata: dict[str, Any] = {KEY_SCHEDULE: json.dumps(state)}
    if isinstance(config.exit_condition, ReinforcementCountExit):
        metadata[KEY_EXIT_REINFORCERS] = config.exit_condition.count
    elif isinstance(config.exit_condition, TimeLimitExit):
        metadata[KEY_EXIT_TIME] = float(config.exit_condition.limit)
    return metadata


def resume_session(
    log_path: str | Path,
    output_path: str | Path,
    *,
    sink: EventSink | None = None,
) -> SessionRunner:
    """Return a runner at the point where the session in ``log_path`` stopped.

    The header of ``log_path`` must hold the :func:`resume_metadata` of the
    session. ``log_path`` may itself be the file of a resumed session.

    The runner writes to ``output_path``, a new file with the header of the
    stopped one, less its wall-clock start and notes, and with the reference
    to it. The first lines are those of the last recorded call that the stop
    kept from being written, at their own times. ``sink`` receives the same
    events as the new file.

    Session time goes on from :attr:`SessionRunner.last_time`: the time
    during which nothing ran is not part of the session. Lines that did not
    come from a runner, such as phase markers, are not carried over.

    Raises
    ------
    ResumeError
        When the log is not valid OKL or its header lacks the metadata, the
        session is finished, the log it continues has changed, or the
        recorded events are not those the schedule produces.
    FileExistsError
        When ``output_path`` has content.
    """
    log_path, output_path = Path(log_path), Path(output_path)
    if output_path.exists() and output_path.stat().st_size > 0:
        raise FileExistsError(f"{output_path} already has content; resume into a new file")

    logs = _read_chain(log_path)
    meta = logs[-1].meta
    metadata = dict(meta.metadata or {})
    recorded = [e for log in logs for e in log.events if isinstance(e, _RUNNER_EVENTS)]
    if any(_is_finish(event) for event in recorded):
        raise ResumeError(f"the session in {log_path} is finished")

    produced = InMemorySink()
    runner = SessionRunner(
        SessionConfig(
            name=meta.session_name,
            schedule=_schedule(metadata, log_path),
            exit_condition=_exit_condition(metadata),
            metadata=metadata,
        ),
        sink=produced,
    )
    _replay(runner, recorded, logs[0].meta.timestamp)
    _check_replay(produced.events, recorded)

    metadata[KEY_OF] = _relative(log_path, output_path.parent)
    metadata[KEY_HASH] = _body_hash(log_path)
    # The versions of the stopped session stay in its own file.
    for name in read_provenance(metadata).versions:
        del metadata[f"version.{name}"]
    metadata |= provenance(installed_versions("operantkit-session-runner"))
    output = OklSink(output_path)
    output.write_header(
        session_name=meta.session_name,
        clock_type=meta.clock_type,
        session_start=meta.timestamp,
        subject_id=meta.subject_id,
        replication_index=meta.replication_index,
        experiment_name=meta.experiment_name,
        protocol_id=meta.protocol_id,
        task_file_hash=meta.task_file_hash,
        metadata=metadata,
        codebook=_codebook(log_path),
    )
    runner.sink = output if sink is None else tee(output, sink)
    for event in produced.events[len(recorded) :]:
        runner.sink.emit(event)
    return runner


def _read(path: Path) -> SessionLog:
    try:
        return read_log(path)
    except (KeyError, ValueError) as exc:
        raise ResumeError(f"{path} is not a valid log: {exc}") from exc


def _read_chain(path: Path) -> list[SessionLog]:
    """The logs of one session, the first file first."""
    logs: list[SessionLog] = []
    seen: set[Path] = set()
    while True:
        seen.add(path.resolve())
        log = _read(path)
        logs.insert(0, log)
        metadata = log.meta.metadata or {}
        if KEY_OF not in metadata:
            return logs
        path = path.parent / str(metadata[KEY_OF])
        if path.resolve() in seen:
            raise ResumeError(f"{path} refers back to itself")
        if _body_hash(path) != metadata.get(KEY_HASH):
            raise ResumeError(f"{path} is not the log that was resumed: its body differs")


def _body_hash(path: Path) -> str:
    """SHA-256 of the complete body lines. Notes added to the header later do not count."""
    lines = path.read_bytes().replace(b"\r\n", b"\n").split(b"\n")[:-1]
    terminator = HEADER_TERMINATOR.encode()
    body = lines[lines.index(terminator) + 1 :] if terminator in lines else []
    return hashlib.sha256(b"\n".join(body)).hexdigest()


def _codebook(path: Path) -> dict[str, tuple[Field, ...]]:
    """The canonical types and those that the header of ``path`` adds."""
    with path.open(encoding="utf-8") as file:
        header, _ = parse_header(file)
    return {**header.codebook, **CANONICAL_CODEBOOK}


def _relative(path: Path, start: Path) -> str:
    try:
        return Path(os.path.relpath(path.resolve(), start.resolve())).as_posix()
    except ValueError:  # on another drive
        return path.resolve().as_posix()


def _schedule(metadata: Mapping[str, Any], path: Path) -> FR | VI:
    if KEY_SCHEDULE not in metadata:
        raise ResumeError(
            f"the header of {path} has no {KEY_SCHEDULE!r}; "
            "it must be written with resume_metadata(config)"
        )
    try:
        state = json.loads(metadata[KEY_SCHEDULE])
        kind, params = state["spec"]["type"], state["spec"]["params"]
        schedule: FR | VI
        if kind == "FR":
            schedule = FR(**params)
        elif kind == "VI":
            schedule = VI(**{**params, "seed": state["seed"]})
        else:
            raise ResumeError(f"only sessions under FR and VI can be resumed, not under {kind}")
        schedule.restore(state)
    except (AttributeError, KeyError, TypeError, json.JSONDecodeError, ContingencyError) as exc:
        raise ResumeError(f"{KEY_SCHEDULE!r} in {path} is not a schedule: {exc}") from exc
    return schedule


def _exit_condition(metadata: Mapping[str, Any]) -> ExitCondition | None:
    if KEY_EXIT_REINFORCERS in metadata:
        count = metadata[KEY_EXIT_REINFORCERS]
        if not isinstance(count, int):
            raise ResumeError(f"{KEY_EXIT_REINFORCERS!r} must be an integer, got {count!r}")
        return ReinforcementCountExit(count=count)
    if KEY_EXIT_TIME in metadata:
        limit = metadata[KEY_EXIT_TIME]
        if not isinstance(limit, int | float):
            raise ResumeError(f"{KEY_EXIT_TIME!r} must be a number, got {limit!r}")
        return TimeLimitExit(limit=limit)
    return None


def _is_finish(event: SessionEvent) -> bool:
    return isinstance(event, StateChangeEvent) and event.to_state == SessionState.FINISHED


def _replay(runner: SessionRunner, recorded: Sequence[SessionEvent], session_start: float) -> None:
    """Make the calls that led to ``recorded`` again."""
    runner.start(recorded[0].timestamp if recorded else session_start)
    try:
        for event in recorded:
            if isinstance(event, ResponseEvent):
                runner.handle_response(event.timestamp, device_time=event.device_time)
            elif isinstance(event, ReinforcerEndEvent):
                runner.end_reinforcement(event.timestamp)
    except ContingencyError as exc:
        raise ResumeError(f"the recorded events cannot be run again: {exc}") from exc


def _check_replay(produced: Sequence[SessionEvent], recorded: Sequence[SessionEvent]) -> None:
    for i, event in enumerate(recorded):
        if i >= len(produced) or not _same(produced[i], event):
            got = produced[i] if i < len(produced) else "nothing"
            raise ResumeError(
                f"line {i + 1} of the session is {event}, where the schedule produces {got}"
            )


def _same(a: SessionEvent, b: SessionEvent) -> bool:
    if isinstance(a, ReinforcerStartEvent) and isinstance(b, ReinforcerStartEvent):
        # The last digit of the potency depends on the platform's math library.
        return math.isclose(a.potency, b.potency) and replace(a, potency=b.potency) == b
    return a == b
