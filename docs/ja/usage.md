# 並立スケジュール、ログファイル、API

:gb: [English](../en/usage.md)

## 並立スケジュール

[contingency-dsl](https://github.com/OperantKit/contingency-dsl) で書いた並立スケジュールを、強化子を 3 回提示するまで動かし、すべてのイベントを受け手に集めます。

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
        runner.end_reinforcement(t)  # 1 秒間の強化子への接近
        continue
    operandum = 0 if (t // 10) % 2 == 0 else 1  # 10 秒ごとにオペランダムを切り替え
    runner.handle_response_on(operandum, t)

print(runner.state_name, runner.reinforcement_count, runner.component_responses)
# FINISHED 3 [7, 5]
print([(e["timestamp"], e["operandum"]) for e in sink.to_dicts() if "potency" in e])
# [(3.0, 0), (7.0, 0), (14.0, 1)]  — 強化子の提示時刻と、それを生んだオペランダム
```

被験体は最初の 10 秒はオペランダム 0 で、そのあとはオペランダム 1 で毎秒 1 回反応します。オペランダム 1 での最初の強化子は 14 秒です。2 秒の切り替え遅延 (COD)、つまり切り替え直後に反応を強化しない時間が過ぎてから始まった 5 回の反応 (FR 5) によるものです。

## ログファイルを同時に書く

`tee` はイベントを複数の受け手に送ります。session-recorder の `OklSink` は、イベントを OperantKit の素のテキストのログである OKL ファイル (短いヘッダと、1 イベントにつきタブ区切りの 1 行) として書きます。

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

## API

- `SessionConfig(name, schedule, exit_condition=None, metadata={})`: 何を動かすか。
- `SessionRunner(config, sink=None, clock=time.time)`: 駆動役。受け手を渡さないと、イベントは `InMemorySink` に送られます。
  - `start(start_time=None)`
  - `handle_response(timestamp, *, device_time=None)`: 単一スケジュールでの反応。
  - `handle_response_on(operandum, timestamp, *, device_time=None)`: 並立スケジュールでの、オペランダム `operandum` (0、1、…) への反応。
  - `device_time` (省略可、両方のメソッド): 機器が自分の時計で反応に付けた時刻。記録用として `ResponseEvent` に残し、スケジュールは `timestamp` だけで進みます。
  - `handle_tick(timestamp)`: 時間の経過。反応が無いあいだも FI・VI・FT・VT・DRO と制限時間を判定させます。
  - `end_reinforcement(timestamp)`: 強化子の提示の終わり。
  - `is_finished`、`is_reinforcing`、`state_name`、`reinforcement_count`、`total_responses`、`component_responses`、`session_metadata`。
  - セッションが終わるまでは、前の呼び出しより前の時刻を渡すと `ScheduleStateError`（`contingency.errors`）、スケジュールに無いオペランダムを渡すと `IndexError` になります。どちらの呼び出しも、反応数と記録を変えません。
- `tee(*sinks)`: 渡したすべての受け手に転送する 1 つの受け手。

session-runner はハードウェアを読みに行きません。装置を読んでこれらのメソッドを呼ぶループは [experiment-io](https://github.com/OperantKit/experiment-io) の `drive` です。すぐ使えるコマンドラインの実行器には [operantkit-cli](https://github.com/OperantKit/operantkit-cli) を使います。
