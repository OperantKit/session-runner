"""Resume a session that stopped partway from its OKL file.

The reference is the same session run without a stop: the lines of the
stopped file and of the file written after it, put together, must be the
lines of the uninterrupted file.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from contingency.schedules.interval import FI, VI
from contingency.schedules.ratio import FR
from experiment_core import (
    InMemorySink,
    ReinforcementCountExit,
    ResponseEvent,
    TimeLimitExit,
)
from session_recorder import OklSink, installed_versions, provenance, read_log, read_provenance
from session_recorder.format import (
    APPARATUS_CODEBOOK,
    CANONICAL_CODEBOOK,
    HEADER_TERMINATOR,
    MAGIC,
    parse_event_line,
    parse_header,
)

from session_runner import (
    ResumeError,
    SessionConfig,
    SessionRunner,
    resume_metadata,
    resume_session,
)
from session_runner.cli import main

START = 10.0
SCHEDULES = {
    "FR": lambda: FR(5),
    "VI-seeded": lambda: VI(4.0, seed=7),
    "VI-unseeded": lambda: VI(4.0),
    "VI-by-the-clock": lambda: VI(4.0, 5, seed=3, timing="by_the_clock", reinforcer_duration=2.5),
}


def _drive(runner: SessionRunner) -> None:
    """A response every 0.7 s, and reinforcers of 2.5 s with one response in each."""
    while not runner.is_finished:
        assert runner.last_time is not None
        if runner.is_reinforcing and isinstance(runner.session.events[-1], ResponseEvent):
            runner.end_reinforcement(runner.last_time + 1.8)
        else:
            runner.handle_response(runner.last_time + 0.7, device_time=runner.last_time)


def _begin(path: Path, schedule, exit_condition) -> SessionRunner:
    config = SessionConfig(name="s", schedule=schedule, exit_condition=exit_condition)
    sink = OklSink(path)
    sink.write_header(
        session_name="s",
        clock_type="ManualClock",
        session_start=START,
        subject_id="v1",
        metadata={"dsl": "x", **resume_metadata(config)},
    )
    runner = SessionRunner(config, sink)
    runner.start(START)
    return runner


def _body(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return lines[lines.index(HEADER_TERMINATOR) + 1 :]


def _cut(full: Path, out: Path, n: int, torn: str = "") -> Path:
    """Write ``full`` as it was after ``n`` body lines and part of the next."""
    lines = full.read_text(encoding="utf-8").splitlines(keepends=True)
    head = lines.index(HEADER_TERMINATOR + "\n") + 1
    out.write_text("".join(lines[: head + n]) + torn, encoding="utf-8")
    return out


@pytest.fixture
def full(tmp_path: Path) -> Path:
    path = tmp_path / "full.okl"
    _drive(_begin(path, FR(5), ReinforcementCountExit(count=3)))
    return path


@pytest.mark.parametrize("exit_condition", [ReinforcementCountExit(count=8), TimeLimitExit(60.0)])
@pytest.mark.parametrize("name", SCHEDULES)
def test_resumed_session_equals_the_uninterrupted_one(
    name: str, exit_condition, tmp_path: Path
) -> None:
    full = tmp_path / "full.okl"
    _drive(_begin(full, SCHEDULES[name](), exit_condition))
    body = _body(full)
    assert sum("reinforcer_start" in line for line in body) >= 5

    for n in range(len(body)):
        stopped = _cut(full, tmp_path / f"{n}.okl", n, torn=body[n][:5])
        before = stopped.read_bytes()
        rest = tmp_path / f"{n}-2.okl"
        _drive(resume_session(stopped, rest))
        assert body[:n] + _body(rest) == body, f"stopped after {n} lines"
        assert stopped.read_bytes() == before


def test_counts_and_time_carry_over(full: Path, tmp_path: Path) -> None:
    body = _body(full)
    n = next(i for i, line in enumerate(body) if "reinforcer_end" in line) + 4
    extra = InMemorySink()
    runner = resume_session(_cut(full, tmp_path / "a.okl", n), tmp_path / "b.okl", sink=extra)
    log = read_log(tmp_path / "a.okl")
    assert runner.reinforcement_count == 1
    assert runner.total_responses == sum(isinstance(e, ResponseEvent) for e in log.events)
    assert runner.last_time == log.events[-1].timestamp
    assert runner.session.start_time == START
    assert extra.events == []  # nothing was missing from the stopped file
    runner.handle_response(runner.last_time + 1.0)
    assert extra.events == read_log(tmp_path / "b.okl").events


def test_new_file_points_to_the_stopped_one(full: Path, tmp_path: Path) -> None:
    stopped = _cut(full, tmp_path / "a.okl", 4)
    (tmp_path / "out").mkdir()
    resume_session(stopped, tmp_path / "out" / "b.okl")
    first, second = read_log(stopped).meta, read_log(tmp_path / "out" / "b.okl").meta
    assert second.metadata == {
        **first.metadata,
        "resume.of": "../a.okl",
        "resume.body_sha256": hashlib.sha256("\n".join(_body(stopped)).encode()).hexdigest(),
        **provenance(installed_versions("operantkit-session-runner")),
    }
    assert (second.session_name, second.subject_id) == ("s", "v1")
    assert (second.clock_type, second.timestamp) == ("ManualClock", START)


def test_a_resumed_session_can_be_resumed(full: Path, tmp_path: Path) -> None:
    body = _body(full)
    a = _cut(full, tmp_path / "a.okl", 6)
    _drive(resume_session(a, tmp_path / "b-full.okl"))
    b = _cut(tmp_path / "b-full.okl", tmp_path / "b.okl", 9, torn="1")
    _drive(resume_session(b, tmp_path / "c.okl"))
    assert _body(a) + _body(b)[:9] + _body(tmp_path / "c.okl") == body

    text = a.read_text(encoding="utf-8")
    a.write_text(text.replace("# meta:", '# notes:\n#   "later"\n# meta:'), encoding="utf-8")
    resume_session(b, tmp_path / "d.okl")  # a note does not change the record
    a.write_text(text.replace("\tresponse\t4\t", "\tresponse\t5\t"), encoding="utf-8")
    assert a.read_text(encoding="utf-8") != text
    with pytest.raises(ResumeError, match="its body differs"):
        resume_session(b, tmp_path / "e.okl")


def test_reference_holds_through_a_symlink(full: Path, tmp_path: Path) -> None:
    stopped = _cut(full, tmp_path / "a.okl", 6)
    (tmp_path / "real" / "deep").mkdir(parents=True)
    (tmp_path / "out").symlink_to(tmp_path / "real" / "deep")
    resume_session(stopped, tmp_path / "out" / "b.okl")
    _drive(resume_session(tmp_path / "out" / "b.okl", tmp_path / "c.okl"))
    files = (stopped, tmp_path / "out" / "b.okl", tmp_path / "c.okl")
    assert [line for file in files for line in _body(file)] == _body(full)


def test_types_of_your_own_stay_declared(tmp_path: Path) -> None:
    config = SessionConfig(schedule=FR(5))
    path = tmp_path / "a.okl"
    OklSink(path).write_header(
        session_name="s",
        clock_type="c",
        session_start=0.0,
        metadata=resume_metadata(config),
        codebook=APPARATUS_CODEBOOK,
    )
    resume_session(path, tmp_path / "b.okl")
    with (tmp_path / "b.okl").open(encoding="utf-8") as file:
        assert parse_header(file)[0].codebook == APPARATUS_CODEBOOK


def _rejected(path: Path, tmp_path: Path, match: str) -> None:
    out = tmp_path / "rejected.okl"
    with pytest.raises(ResumeError, match=match):
        resume_session(path, out)
    assert not out.exists()


def test_a_finished_session_is_rejected(full: Path, tmp_path: Path) -> None:
    _rejected(full, tmp_path, "finished")
    with full.open("a", encoding="utf-8", newline="") as file:
        file.write("99.0\tresponse\t99\t-\t-\n")  # a response after the end is recorded too
    _rejected(full, tmp_path, "finished")


def test_a_log_without_the_schedule_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "a.okl"
    OklSink(path).write_header(session_name="s", clock_type="c", session_start=0.0)
    _rejected(path, tmp_path, "resume_metadata")
    path.write_text("", encoding="utf-8")
    _rejected(path, tmp_path, "resume_metadata")
    path.write_text("# OKL v1\n# session_name = ", encoding="utf-8")
    _rejected(path, tmp_path, "not a valid log")


def test_a_log_the_schedule_does_not_produce_is_rejected(full: Path, tmp_path: Path) -> None:
    path = _cut(full, tmp_path / "a.okl", 9)
    text = path.read_text(encoding="utf-8")
    changed = text.replace('\\"n\\": 5', '\\"n\\": 4')
    assert changed != text
    path.write_text(changed, encoding="utf-8")
    _rejected(path, tmp_path, "line")


def test_a_file_that_exists_is_not_overwritten(full: Path, tmp_path: Path) -> None:
    stopped = _cut(full, tmp_path / "a.okl", 4)
    before = stopped.read_bytes()
    with pytest.raises(FileExistsError):
        resume_session(stopped, stopped)
    assert stopped.read_bytes() == before


def test_metadata_is_for_schedules_that_can_be_restored() -> None:
    with pytest.raises(ResumeError, match="FR and VI"):
        resume_metadata(SessionConfig(schedule=FI(5.0)))
    used = SessionConfig(schedule=FR(5))
    runner = SessionRunner(used)
    runner.start(0.0)
    runner.handle_response(1.0)
    with pytest.raises(ResumeError, match="before the session starts"):
        resume_metadata(used)


# ---------------------------------------------------------------- command


def _conforms(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == MAGIC
    header, consumed = parse_header(iter(lines))
    assert header.codebook == CANONICAL_CODEBOOK
    for line in lines[consumed:]:
        parse_event_line(line, header.codebook)
    read_log(path, on_unknown="error")


@pytest.mark.parametrize("schedule", ["FR 5", "VI 10-s"])
@pytest.mark.parametrize("stop", [["--exit-reinforcers", "4"], ["--exit-time", "70"]])
def test_command_resumes_a_stopped_log(schedule: str, stop: list[str], tmp_path: Path) -> None:
    full = tmp_path / "full.okl"
    assert main(["--schedule", schedule, *stop, "--output", str(full)]) == 0
    body = _body(full)
    for n in range(len(body)):
        stopped = _cut(full, tmp_path / f"{n}.okl", n, torn=body[n][:5])
        assert main(["--resume", str(stopped)]) == 0
        rest = tmp_path / f"{n}-resumed.okl"
        _conforms(rest)
        assert body[:n] + _body(rest) == body


@pytest.mark.parametrize(
    "argv",
    [
        ["--schedule", "FR 5", "--output", "x.okl"],  # no exit condition
        ["--schedule", "FR 5", "--exit-reinforcers", "1"],  # no output
        ["--schedule", "FR 5", "--exit-reinforcers", "0", "--output", "x.okl"],
        ["--schedule", "FR 5", "--exit-time", "nan", "--output", "x.okl"],
        ["--schedule", "FI 5-s", "--exit-reinforcers", "1", "--output", "x.okl"],
        ["--schedule", "FR", "--exit-reinforcers", "1", "--output", "x.okl"],
        ["--resume", "missing.okl"],
        ["--resume", "missing.okl", "--exit-reinforcers", "1"],
        ["--resume", "missing.okl", "--response-interval", "2"],
    ],
)
def test_command_rejects(argv: list[str], tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as stopped:
        main(argv)
    assert stopped.value.code == 2
    assert "error:" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_command_resumes_only_its_own_logs(full: Path, tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit):
        main(["--resume", str(_cut(full, tmp_path / "a.okl", 4))])
    assert "operantkit-session" in capsys.readouterr().err
    assert not (tmp_path / "a-resumed.okl").exists()


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("virtual.response_interval = 1.0", "virtual.response_interval = -1.0"),
        ("virtual.response_interval = 1.0", 'virtual.response_interval = "1.0"'),
        ("resume.exit_reinforcers = 4", "x = 4"),
        ("resume.exit_reinforcers = 4", 'resume.exit_reinforcers = "4"'),
    ],
)
def test_command_rejects_a_changed_header(old: str, new: str, tmp_path: Path) -> None:
    full = tmp_path / "full.okl"
    main(["--schedule", "FR 5", "--exit-reinforcers", "4", "--output", str(full)])
    stopped = _cut(full, tmp_path / "a.okl", 6)
    text = stopped.read_text(encoding="utf-8")
    assert old in text
    stopped.write_text(text.replace(old, new), encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main(["--resume", str(stopped)])
    assert error.value.code == 2
    assert not (tmp_path / "a-resumed.okl").exists()


def test_command_says_how_to_go_on_after_a_failed_write(tmp_path: Path, capsys) -> None:
    argv = ["--schedule", "FR 5", "--exit-reinforcers", "2", "--output"]
    whole = tmp_path / "whole" / "a.okl"  # the same name: it is in the header
    assert main([*argv, str(whole)]) == 0
    lines = whole.read_bytes().splitlines(keepends=True)
    body = lines.index(f"{HEADER_TERMINATOR}\n".encode()) + 1
    out = tmp_path / "a.okl"
    with _no_file_longer_than(len(b"".join(lines[: body + 5]))):
        with pytest.raises(SystemExit) as error:
            main([*argv, str(out)])
    assert error.value.code == 1
    assert len(read_log(out).raw_records) == 5
    assert f"--resume {out}" in capsys.readouterr().err
    assert main(["--resume", str(out)]) == 0


@contextlib.contextmanager
def _no_file_longer_than(size: int) -> Iterator[None]:
    """The system refuses to write past ``size``, as on a full disk."""
    resource = pytest.importorskip("resource", reason="needs a limit on the size of files")
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))


def test_a_log_with_habituation_responses_is_refused(tmp_path: Path) -> None:
    config = SessionConfig(name="s", schedule=FR(3))
    sink = OklSink(tmp_path / "a.okl")
    sink.write_header(
        session_name="s",
        clock_type="ManualClock",
        session_start=0.0,
        metadata=resume_metadata(config),
    )
    runner = SessionRunner(config, sink)
    runner.begin_phase("habituation", 0.0)
    runner.handle_response(1.0)
    runner.end_phase(5.0)
    runner.start(5.0)
    runner.handle_response(6.0)
    with pytest.raises(ResumeError):
        resume_session(tmp_path / "a.okl", tmp_path / "b.okl")
    assert not (tmp_path / "b.okl").exists()


def test_the_resumed_file_has_the_versions_of_the_resuming_software(
    full: Path, tmp_path: Path
) -> None:
    stopped = _cut(full, tmp_path / "a.okl", 4)
    text = stopped.read_text(encoding="utf-8")
    old = '# meta:\n#   version.gone = "0.1"\n#   version.operantkit-session-runner = "0.0.1"\n'
    stopped.write_text(text.replace("# meta:\n", old, 1), encoding="utf-8")
    resume_session(stopped, tmp_path / "b.okl")
    found = read_provenance(read_log(tmp_path / "b.okl").meta.metadata).versions
    assert "gone" not in found
    assert found["operantkit-session-runner"] != "0.0.1"
