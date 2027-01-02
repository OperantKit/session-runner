"""``operantkit-session``: a virtual session that can be stopped and resumed.

The virtual subject responds at a fixed interval, counted from the last
response, from the end of the last reinforcer, or from the start. Time is
simulated. Everything the subject does follows from the log, so a log that
stops partway is enough to continue it::

    operantkit-session --schedule "FR 5" --exit-reinforcers 20 --output a.okl
    operantkit-session --resume a.okl

The second command leaves ``a.okl`` as it is and writes ``a-resumed.okl``.
"""

from __future__ import annotations

import argparse
import math
import secrets
from collections.abc import Sequence
from pathlib import Path

from contingency import from_dsl
from contingency.bridge import draws_without_seed
from contingency_dsl import DslError, parse
from experiment_core import ReinforcementCountExit, TimeLimitExit
from session_recorder import OklSink, installed_versions, provenance, read_log

from .config import SessionConfig
from .resume import (
    KEY_EXIT_REINFORCERS,
    KEY_EXIT_TIME,
    ResumeError,
    resume_metadata,
    resume_session,
)
from .runner import SessionRunner

KEY_INTERVAL = "virtual.response_interval"
KEY_DURATION = "virtual.reinforcer_duration"

DEFAULT_INTERVAL = 1.0
DEFAULT_DURATION = 3.0


def _positive(text: str) -> float:
    value = float(text)
    if not 0 < value < math.inf:
        raise argparse.ArgumentTypeError(f"must be > 0 and finite, got {text}")
    return value


def _duration(text: str) -> float:
    value = float(text)
    if not 0 <= value < math.inf:
        raise argparse.ArgumentTypeError(f"must be >= 0 and finite, got {text}")
    return value


def _count(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {text}")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="operantkit-session",
        description="Run a session with a virtual subject that responds at a fixed interval, "
        "or resume one that stopped partway.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--schedule", metavar="DSL", help='an FR or a VI, such as "FR 5"')
    source.add_argument(
        "--resume",
        metavar="OKL",
        type=Path,
        help="continue the session in this log, which is left as it is",
    )
    stop = parser.add_mutually_exclusive_group()
    stop.add_argument(
        "--exit-reinforcers", metavar="N", type=_count, help="end after N reinforcers"
    )
    stop.add_argument("--exit-time", metavar="S", type=_positive, help="end after S seconds")
    parser.add_argument(
        "--output",
        metavar="OKL",
        type=Path,
        help="a new file; with --resume, <name>-resumed next to the stopped log by default",
    )
    parser.add_argument(
        "--response-interval",
        metavar="S",
        type=_positive,
        help=f"seconds between responses (default {DEFAULT_INTERVAL})",
    )
    parser.add_argument(
        "--reinforcer-duration",
        metavar="S",
        type=_duration,
        help=f"seconds of each reinforcer (default {DEFAULT_DURATION})",
    )
    return parser


def _start(args: argparse.Namespace) -> SessionRunner:
    limit = (
        TimeLimitExit(args.exit_time)
        if args.exit_time is not None
        else ReinforcementCountExit(args.exit_reinforcers)
    )
    program = parse(args.schedule)
    # The log keeps the seed, so the values of the session can be drawn again.
    seed = secrets.randbits(32) if draws_without_seed(program) else None
    config = SessionConfig(
        name=args.output.stem,
        schedule=from_dsl(program, default_seed=seed),
        exit_condition=limit,
    )
    config.metadata = {
        "dsl": args.schedule,
        KEY_INTERVAL: (
            DEFAULT_INTERVAL if args.response_interval is None else args.response_interval
        ),
        KEY_DURATION: (
            DEFAULT_DURATION if args.reinforcer_duration is None else args.reinforcer_duration
        ),
        **resume_metadata(config),
        **provenance(installed_versions("operantkit-session-runner"), schedule_seed=seed),
    }
    sink = OklSink(args.output)
    sink.write_header(
        session_name=config.name,
        clock_type="ManualClock",
        session_start=0.0,
        metadata=config.metadata,
    )
    runner = SessionRunner(config, sink)
    runner.start(0.0)
    return runner


def _resume(args: argparse.Namespace) -> SessionRunner:
    metadata = read_log(args.resume).meta.metadata or {}
    interval, duration = metadata.get(KEY_INTERVAL), metadata.get(KEY_DURATION)
    if (
        not (isinstance(interval, int | float) and 0 < interval < math.inf)
        or not (isinstance(duration, int | float) and 0 <= duration < math.inf)
        or not (KEY_EXIT_REINFORCERS in metadata or KEY_EXIT_TIME in metadata)
    ):
        raise ResumeError(f"{args.resume} was not written by the operantkit-session command")
    return resume_session(args.resume, args.output)


def _run(runner: SessionRunner) -> None:
    interval = runner.config.metadata[KEY_INTERVAL]
    duration = runner.config.metadata[KEY_DURATION]
    limit = runner.config.exit_condition
    start = runner.session.start_time or 0.0
    end = start + limit.limit if isinstance(limit, TimeLimitExit) else math.inf
    while not runner.is_finished:
        now = runner.last_time or 0.0
        if runner.is_reinforcing:
            runner.end_reinforcement(now + duration)
        elif now + interval < end:
            runner.handle_response(now + interval)
        else:
            runner.handle_tick(end)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.resume is None:
        if args.output is None:
            parser.error("--schedule needs --output")
        if args.exit_reinforcers is None and args.exit_time is None:
            parser.error("--schedule needs --exit-reinforcers or --exit-time")
    else:
        for name in ("exit_reinforcers", "exit_time", "response_interval", "reinforcer_duration"):
            if getattr(args, name) is not None:
                option = "--" + name.replace("_", "-")
                parser.error(f"{option} comes from the log; it cannot be given with --resume")
        if args.output is None:
            args.output = args.resume.with_name(f"{args.resume.stem}-resumed{args.resume.suffix}")
    try:
        runner = _start(args) if args.resume is None else _resume(args)
    except KeyError as exc:  # a log line of an undeclared type
        parser.error(str(exc.args[0]))
    except (DslError, ValueError, OSError, RuntimeError) as exc:
        parser.error(str(exc))
    try:
        _run(runner)
    except OSError as exc:
        parser.exit(
            1,
            f"{parser.prog}: error: {exc}; the session stopped, continue: --resume {args.output}\n",
        )
    print(
        f"{args.output}: {runner.reinforcement_count} reinforcers, "
        f"{runner.total_responses} responses, {runner.last_time} s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
