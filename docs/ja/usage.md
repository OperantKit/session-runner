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

## 馴化から始める

`begin_phase` はスケジュールの無い局面を始めます。その間の反応は記録されますが、スケジュールには届きません。実験者が次へ進めるときに `end_phase` で終え、`start` でスケジュールが最初から動きます。

```python
from session_recorder import read_log

okl_sink = OklSink("habituation.okl")
okl_sink.write_header(session_name="habituation", clock_type="ManualClock", session_start=0.0)
runner = SessionRunner(
    SessionConfig(schedule=ScheduleBuilder.fr(2), exit_condition=ReinforcementCountExit(count=1)),
    sink=okl_sink,
)

runner.begin_phase("habituation", 0.0)
runner.handle_response(12.5)
runner.end_phase(60.0)  # 実験者が終える

runner.start(60.0, phase="training")
runner.handle_response(61.0)
runner.handle_response(62.0)
runner.end_reinforcement(65.0)

print([(p.label, p.responses, p.ended_by) for p in runner.phases])
# [('habituation', 1, 'experimenter'), ('training', 2, 'reinforcers')]
print([(m.timestamp, m.kind, m.label) for m in read_log("habituation.okl").phase_markers])
# [(0.0, 'enter', 'habituation'), (60.0, 'exit', 'habituation'), (60.0, 'enter', 'training'), (65.0, 'exit', 'training')]
```

12.5 秒の反応は、ログと馴化の局面の反応数に入り、FR 2 には入りません。強化子は 61 秒と 62 秒の 2 回の反応の後に出ます。制限時間や間隔も、同じように 60 秒から数えます。

- 局面の境目は、`OklSink` のように `write_phase_enter` と `write_phase_exit` を持つ受け手にだけ届きます。`InMemorySink` には反応だけが届くので、境目は `runner.phases` で読みます。
- セッションが終わった後の反応は、何も知らせずに捨てます。残すには、`is_finished` が真になったときに `begin_phase` を呼びます。

## 途中で止まったセッションの再開

FR か VI のセッションの途中でプログラムが落ちたとき、残りをログから続けられます。開始の前に `resume_metadata(config)` を header に入れておきます。中身はスケジュール（seed を指定しなかった VI では、引いた seed を含む）と終了条件です。`resume_session` は、記録された反応を新しいセッションに入れ直し、止まった所から続けられる runner を返します。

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
# ここでプログラムが止まる。3 回のうち 2 回の反応が記録されている。

runner = resume_session("stopped.okl", "rest.okl")
print(runner.total_responses, runner.last_time)  # 2 2.0
runner.handle_response(runner.last_time + 1.0)
print(runner.state_name)  # REINFORCING
```

- **止まったログは読むだけです。** 残りは 2 本目のファイルに書きます。その header は 1 本目の写し（壁時計の開始時刻と notes を除く）で、1 本目を指します。`resume.of` は 2 本目から見た相対パス、`resume.body_sha256` は 1 本目の本文のハッシュで、別のログに入れ替わっていれば気づけます。再開したセッションも、もう一度再開できます。
- **ファイルの本文を順につなぐと、セッションの本文になります。** 最後の呼び出しが出した行のうち、止まって書かれなかった物は、2 本目の先頭に元の時刻で入ります。途中で切れた行は捨てます。
- **止まっていた時間は記録に入りません。** セッションの時刻は `last_time` から続きます。何も動いていない間の反応は失われます。
- **自分で書いた行は引き継ぎません。** 局面の印や刺激など、runner の外で書いた行は 1 本目にだけ残ります。
- **セッションの外の反応があるログは再開できません。** 馴化の局面の反応が入っていると、`ResumeError` になります。
- **合わないログは断ります。** OKL として読めない、header に上の情報が無い、セッションが終わっている、スケジュールが FR でも VI でもない、記録された出来事がそのスケジュールから出ない、のどれかなら `ResumeError` になり、何も書きません。

FR と VI に `state()`・`restore()` がある contingency-py が要ります。

`operantkit-session` コマンドは、模擬の時間の中で一定の間隔で反応する仮想被験体で、同じことをします。

```bash
operantkit-session --schedule "FR 5" --exit-reinforcers 20 --output a.okl
operantkit-session --resume a.okl   # a.okl が途中で止まっていれば、a-resumed.okl を書く
```

再開できるのは、このコマンドが書いたログだけです。装置は開きません。

## API

- `SessionConfig(name, schedule, exit_condition=None, metadata={})`: 何を動かすか。
- `SessionRunner(config, sink=None, clock=time.time)`: 駆動役。受け手を渡さないと、イベントは `InMemorySink` に送られます。
  - `begin_phase(label, timestamp=None, *, context=None)`: スケジュールの無い局面を始めます。`start` の前か、セッションが終わった後に使います。`context` (`name`・`time`・`location`・`cue` のどれかを持つ辞書) はログに書かれます。
  - `end_phase(timestamp=None, *, ended_by="experimenter")`: その局面を終えます。呼び出す側のコードが時間や反応数で終えたときは `"time"` か `"responses"` を渡します。
  - `start(start_time=None, *, phase=None, context=None)`: スケジュールを始めます。2 回目の呼び出しは `RuntimeError` になります。`phase` を渡すと、セッションをその名前の局面として記録し、セッションが終わると局面も終わります。`exit_condition` が無いとセッションは終わらないので、その局面の終わりはログに残りません。
  - `handle_response(timestamp, *, device_time=None)`: 単一スケジュールでの反応。
  - `handle_response_on(operandum, timestamp, *, device_time=None)`: 並立スケジュールでの、オペランダム `operandum` (0、1、…) への反応。
  - `begin_phase` で始めた局面の外では、`start` より前の反応と時間の刻みは `RuntimeError` になり、セッションが終わった後の反応は記録も計数もされません。
  - `device_time` (省略可、両方のメソッド): 機器が自分の時計で反応に付けた時刻。記録用として `ResponseEvent` に残し、スケジュールは `timestamp` だけで進みます。
  - `handle_tick(timestamp)`: 時間の経過。反応が無いあいだも FI・VI・FT・VT・DRO と制限時間を判定させます。
  - `end_reinforcement(timestamp)`: 強化子の提示の終わり。
  - `phases`: `PhaseSpan(label, start_time, end_time, ended_by, responses)` のリスト。`total_responses` と `component_responses` はセッションの反応だけを数えます。
  - `is_finished`、`is_reinforcing`、`state_name`、`reinforcement_count`、`total_responses`、`component_responses`、`last_time`、`session_metadata`。
  - セッションが終わるまでは、前の呼び出しより前の時刻を渡すと `ScheduleStateError`（`contingency.errors`）、スケジュールに無いオペランダムを渡すと `IndexError` になります。どちらの呼び出しも、反応数と記録を変えません。
- `tee(*sinks)`: 渡したすべての受け手に転送する 1 つの受け手。

session-runner はハードウェアを読みに行きません。装置を読んでこれらのメソッドを呼ぶループは [experiment-io](https://github.com/OperantKit/experiment-io) の `drive` です。すぐ使えるコマンドラインの実行器には [operantkit-cli](https://github.com/OperantKit/operantkit-cli) を使います。
