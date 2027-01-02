# session-runner

:gb: [English README](README.md)

**外部の入力とセッションを結ぶ駆動部。**

反応・時間の経過・強化の終了を呼び出しとして受け取り、セッションを進め、生じた出来事を受け手 (sink) へ渡す。入力の源を問わない。GUI、ゲーム、Web サーバ、装置のループが、同じ 4 つの呼び出しでセッションを駆動する。

| 呼び出し | 意味 |
|---|---|
| `handle_response(t)` | 時刻 `t` の反応 |
| `handle_response_on(i, t)` | 並立スケジュールでの、オペランダム `i` への反応 |
| `handle_tick(t)` | 反応を伴わない時間の経過 |
| `end_reinforcement(t)` | 強化子の提示の終了 |

## 保証

- **順序の保存。** 各呼び出しで生じた出来事は、その呼び出しが返る前に、生じた順で受け手へ渡る。
- **受け手の独立。** `EventSink` を満たす任意の対象が受け手となる。`tee` は、1 つのセッションを複数の受け手へ同じ順序で配る。
- **馴化の分離。** セッションの前後に `begin_phase` で始めた局面の反応は、記録し、スケジュールには渡さない。
- **強化中の反応の分離。** 強化子の提示中の反応は記録し、スケジュールには数えない。
- **制限時間の適用。** `TimeLimitExit` のもとで制限時刻以後に届いた反応は、記録せずにセッションを終える。強化子の提示中であれば、反応を記録し、提示の終了とともに終える。
- **機器時刻の分離。** `device_time` は記録にのみ残り、スケジュールの判定に影響しない。
- **止まったセッションの再開。** FR と VI では、`resume_session` がログからセッションを組み立て直し、残りを 2 本目のファイルに書く。止まったログは変えない。

## インタフェース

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

時間に基づくスケジュールと制限時間は、`handle_tick` を呼んだ時点で評価される。反応のない区間では、呼び出し側が時刻を与え続ける。

[並立スケジュール、記録の同時書き込み、止まったセッションの再開、API の全体](docs/ja/usage.md)

## 導入

Python 3.11 以上を要する。

```bash
pip install operantkit-session-runner
```

import 名は `session_runner` である。

## 境界

- 装置を読まない。時刻も生成しない。入力と時刻は、呼び出し側が与える。`operantkit-session` コマンドだけが、模擬の時間で動く仮想被験体を持つ。
- 逆行する時刻は例外となり、その呼び出しは反応数も記録も変えない。時刻の単調性は、呼び出し側が守らなければならない。
- セッションが終わった後の反応は、知らせずに捨てる。残すには、`begin_phase` で局面を始める。
- `start` より前の、局面の外での反応と時間の経過は、例外となる。
- 1 つの `SessionRunner` は、1 個体の 1 セッションに対応する。
- API は安定していない。

## 位置

| 層 | パッケージ |
|---|---|
| 強化の判定 | [contingency-py](https://github.com/OperantKit/contingency-py) |
| セッションの状態 | [experiment-core](https://github.com/OperantKit/experiment-core) |
| **入力とセッションの接続** | **session-runner** |
| 装置の入出力 | [experiment-io](https://github.com/OperantKit/experiment-io) |
| 記録 | [session-recorder](https://github.com/OperantKit/session-recorder) |

[operantkit-cli](https://github.com/OperantKit/operantkit-cli) は、これらを 1 つのコマンドに束ねる。[session-visualizer](https://github.com/OperantKit/session-visualizer) は、受け手としてセッションを表示する。

## 検証

```bash
pip install -e ".[test]"
pytest
```

## 文書

- [使い方と API](docs/ja/usage.md)
- [AI のコーディングエージェント向けの案内](AGENTS.md)

MIT ライセンス。[LICENSE](LICENSE)
