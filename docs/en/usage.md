# Concurrent schedules, log files, and the API

:jp: [日本語版](../ja/usage.md)

## A concurrent schedule

Run a concurrent schedule written in [contingency-dsl](https://github.com/OperantKit/contingency-dsl) until three reinforcers have been delivered, with every event captured by a sink:

```python
from contingency_dsl import parse
from contingency import from_dsl
from experiment_core import InMemorySink, ReinforcementCountExit
from session_runner import SessionConfig, SessionRunner

sink = InMemorySink()
runner = SessionRunner(
    SessionConfig(
        name="conc-fr",
        schedule=from_dsl(parse("Conc(FR 3, FR 5, COD=2-s)")),
        exit_condition=ReinforcementCountExit(count=3),
    ),
    sink=sink,
)
runner.start(start_time=0.0)
t = 0.0
while not runner.is_finished:
    t += 1.0
    if runner.is_reinforcing:
        runner.end_reinforcement(t)  # 1-s reinforcer access
        continue
    operandum = 0 if (t // 10) % 2 == 0 else 1  # switch operanda every 10 s
    runner.handle_response_on(operandum, t)

print(runner.state_name, runner.reinforcement_count, runner.component_responses)
# FINISHED 3 [7, 5]
print([(e["timestamp"], e["operandum"]) for e in sink.to_dicts() if "potency" in e])
# [(3.0, 0), (7.0, 0), (14.0, 1)]  — reinforcer onsets and the operandum that produced them
```

The subject responds once per second on operandum 0 for the first 10 s and on operandum 1 afterwards. The first reinforcer on operandum 1 comes at 14 s: five responses (FR 5) that start after the 2-s changeover delay (COD), the time after a switch during which no response is reinforced.

## Writing a log file at the same time

`tee` sends the events to several sinks. `OklSink` from session-recorder writes them as an OKL file, OperantKit's plain-text log: a short header and one tab-separated line per event.

```python
from contingency import ScheduleBuilder
from session_recorder import OklSink
from session_runner import tee

okl_sink = OklSink("session.okl")
okl_sink.write_header(session_name="demo", clock_type="ManualClock", session_start=0.0)

runner = SessionRunner(
    SessionConfig(name="demo", schedule=ScheduleBuilder.fr(3)),
    sink=tee(InMemorySink(), okl_sink),
)
```

## Resuming a session that stopped partway

When the program dies during a session under an FR or a VI, the rest can be run from the log. Put `resume_metadata(config)` into the header before the start; it holds the schedule, with the seed that an unseeded VI drew, and the exit condition. `resume_session` then runs the recorded responses through a new session and returns a runner at the point of the stop.

```python
from session_runner import resume_metadata, resume_session

config = SessionConfig(
    name="fr3", schedule=ScheduleBuilder.fr(3), exit_condition=ReinforcementCountExit(count=2)
)
first = OklSink("stopped.okl")
first.write_header(
    session_name="fr3",
    clock_type="ManualClock",
    session_start=0.0,
    metadata=resume_metadata(config),
)
runner = SessionRunner(config, sink=first)
runner.start(0.0)
for t in (1.0, 2.0):
    runner.handle_response(t)
# The program stops here: two of the three responses are recorded.

runner = resume_session("stopped.okl", "rest.okl")
print(runner.total_responses, runner.last_time)  # 2 2.0
runner.handle_response(runner.last_time + 1.0)
print(runner.state_name)  # REINFORCING
```

- **The stopped log is only read.** The rest goes to a second file. Its header repeats that of the first, less the wall-clock start and the notes, and names the first: `resume.of` is the path relative to the second file, and `resume.body_sha256` the hash of its body, so that another log in its place is noticed. A resumed session can be resumed again.
- **The body lines of the files, in order, are those of the session.** What the last call produced and the stop kept from being written comes first in the second file, at its own time. A line that was cut off is left out.
- **The time of the stop is not in the record.** Session time goes on from `last_time`. Responses made while nothing ran are lost.
- **Lines of your own are not carried over.** Phase markers, stimuli, and other lines written beside the runner stay in the first file.
- **A log that does not fit is refused.** `ResumeError` is raised, and nothing is written, when the log is not valid OKL, its header lacks the metadata, the session is finished, the schedule is neither FR nor VI, or the schedule does not produce the recorded events.

This needs a contingency-py whose FR and VI have `state()` and `restore()`.

The `session-runner` command does the same with a virtual subject that responds at a fixed interval in simulated time:

```bash
session-runner --schedule "FR 5" --exit-reinforcers 20 --output a.okl
session-runner --resume a.okl   # if a.okl stopped partway: writes a-resumed.okl
```

It resumes only logs that it wrote. It opens no device.

## API

- `SessionConfig(name, schedule, exit_condition=None, metadata={})`: what to run.
- `SessionRunner(config, sink=None, clock=time.time)`: the driver. Without a sink, events go to an `InMemorySink`.
  - `start(start_time=None)`
  - `handle_response(timestamp, *, device_time=None)`: a response under a single schedule.
  - `handle_response_on(operandum, timestamp, *, device_time=None)`: a response on operandum `operandum` (0, 1, …) under a concurrent schedule.
  - `device_time` (optional, both methods): the time the apparatus stamped on the response with its own clock. It is stored on the `ResponseEvent` for the record; the schedule runs on `timestamp` only.
  - `handle_tick(timestamp)`: the passage of time, so FI, VI, FT, VT, DRO, and time limits are evaluated when no response occurs.
  - `end_reinforcement(timestamp)`: the end of reinforcer delivery.
  - `is_finished`, `is_reinforcing`, `state_name`, `reinforcement_count`, `total_responses`, `component_responses`, `last_time`, `session_metadata`.
  - Until the session is finished, a time before that of an earlier call raises `ScheduleStateError` (from `contingency.errors`), and an operandum the schedule does not have raises `IndexError`. Neither call changes the counts or the record.
- `tee(*sinks)`: one sink that forwards to all of them.

session-runner does not poll hardware; the loop that reads devices and calls these methods is `drive` in [experiment-io](https://github.com/OperantKit/experiment-io). For a ready-made command-line runner use [operantkit-cli](https://github.com/OperantKit/operantkit-cli).
