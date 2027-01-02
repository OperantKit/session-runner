# session-runner

:jp: [日本語版 README](README.ja.md)

**The driver that joins external input to a session.**

It receives responses, the passage of time, and the end of reinforcement as calls, advances the session, and passes the resulting events to a sink. The source of the input does not matter. A GUI, a game, a web server, and a device loop drive a session through the same four calls.

| Call | Meaning |
|---|---|
| `handle_response(t)` | A response at time `t` |
| `handle_response_on(i, t)` | A response on operandum `i` of a concurrent schedule |
| `handle_tick(t)` | Time that passes without a response |
| `end_reinforcement(t)` | The end of a reinforcer delivery |

## Guarantees

- **Order is preserved.** The events of a call reach the sink before the call returns, in the order in which they arose.
- **Sinks are interchangeable.** Anything that satisfies `EventSink` can be a sink. `tee` delivers one session to several sinks in the same order.
- **Habituation is kept apart.** Responses in a phase begun with `begin_phase`, before or after the session, are recorded and never reach the schedule.
- **Responses during reinforcement are kept apart.** They are recorded and do not count toward the schedule.
- **Time limits apply to responses.** Under `TimeLimitExit`, a response at or after the limit ends the session and is not recorded. During a reinforcer delivery, responses are still recorded, and the session ends with the delivery.
- **Device time is kept apart.** `device_time` enters the record only and never affects a decision of the schedule.
- **A stopped session can be resumed.** For FR and VI, `resume_session` rebuilds the session from its log and writes the rest to a second file. The stopped log is not changed.

## Interface

```python
from contingency_dsl import parse
from contingency import from_dsl
from experiment_core import InMemorySink, ReinforcementCountExit
from session_runner import SessionConfig, SessionRunner

sink = InMemorySink()
runner = SessionRunner(
    SessionConfig(
        name="demo",
        schedule=from_dsl(parse("FR 3")),
        exit_condition=ReinforcementCountExit(count=1),
    ),
    sink=sink,
)

runner.start(0.0)
for t in (1.0, 2.0, 3.0):
    runner.handle_response(t)
print(runner.state_name)  # REINFORCING

runner.end_reinforcement(6.0)
print(runner.state_name, runner.total_responses)  # FINISHED 3
print([(type(e).__name__, e.timestamp) for e in sink.events][3:6])
# [('ResponseEvent', 3.0), ('ReinforcerStartEvent', 3.0), ('StateChangeEvent', 3.0)]
```

Time-based schedules and time limits are evaluated when `handle_tick` is called. Where no response arrives, the caller keeps supplying the time.

[Concurrent schedules, writing a log at the same time, starting with a habituation period, resuming a stopped session, and the full API](docs/en/usage.md)

## Installation

Python 3.11 or newer is required.

```bash
pip install operantkit-session-runner
```

The import name is `session_runner`.

## Scope

- It reads no device and generates no time. The caller supplies both the input and the time. Only the `operantkit-session` command has a virtual subject, with simulated time.
- A time that runs backward raises an exception, and the call changes neither the counts nor the record. The caller must keep time monotonic.
- Responses after the session has finished are dropped without a message. To keep them, begin a phase with `begin_phase`.
- A response or a tick before `start` and outside a phase raises an exception.
- One `SessionRunner` corresponds to one session of one subject.
- The API is not stable.

## Position

| Layer | Package |
|---|---|
| Deciding reinforcement | [contingency-py](https://github.com/OperantKit/contingency-py) |
| State of the session | [experiment-core](https://github.com/OperantKit/experiment-core) |
| **Joining input to the session** | **session-runner** |
| Device input and output | [experiment-io](https://github.com/OperantKit/experiment-io) |
| Recording | [session-recorder](https://github.com/OperantKit/session-recorder) |

[operantkit-cli](https://github.com/OperantKit/operantkit-cli) binds these into one command. [session-visualizer](https://github.com/OperantKit/session-visualizer) displays a session as one of its sinks.

## Verification

```bash
pip install -e ".[test]"
pytest
```

## Documents

- [Usage and API](docs/en/usage.md)
- [Notes for AI coding agents](AGENTS.md)

MIT License. [LICENSE](LICENSE)
