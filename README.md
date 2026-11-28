# harness-1st: 汎用 TDD マルチエージェント・ハーネス（Claude Code 用）

設計書「汎用 TDD マルチエージェント・ハーネス設計」をそのまま実装したものです。

- **流れはコードが決める**: `harness/controller.py`（制御層）がフェーズ遷移・差し戻し・モデル昇格・停止を決める
- **合否は機械チェックが決める**: `harness/checks.py` の結果だけで判定する。LLM の自己申告やレビューの OK は使わない
- **判断はオーケストレーター、作業は担当エージェント**: 各担当は `.claude/agents/` のサブエージェント定義で、モデルと effort が別々
- **テストは仕様**: 人が承認したテストは凍結され、実装担当は変更できない（フック + 改変検知）

## 構成

```
claude-config/       .claude/ に配置する中身（setup.sh / install.sh がコピーする）
  agents/            担当エージェント 7 種（model / effort / tools を個別に指定）
  commands/          /harness-check, /harness-status（対話セッション用）
  settings.json      書き込み制限フック（PreToolUse）
harness/
  config.json        パス・機械チェックのコマンド・担当ごとのモデル・昇格ルール・予算
  controller.py      制御層（ステートマシン）
  checks.py          機械チェック（必須ゲート）
  hcommon.py         共通処理
  hooks/             guard_write.py（ファイル書き込み）/ guard_bash.py（シェル経由の変更）
notes/               調査メモと判断記録（エージェントが書く）
requirements/        要件ファイル（人が書く）
CLAUDE.md            Claude Code が読むプロジェクトのルール
setup.sh             このフォルダで開発するとき、claude-config/ を .claude/ に配置する
install.sh           既存プロジェクトへの導入スクリプト
.harness/            実行状態・ログ・差分（自動生成、git 管理外）
```

## 担当とモデル

| 担当 | モデル | effort | 書き込み範囲 | 役割 |
| --- | --- | --- | --- | --- |
| orchestrator | Opus | high（計画時 xhigh） | なし | 分解・難易度判定・行き詰まりの分析 |
| investigator | Sonnet | high | notes/ | 既存コード・影響範囲の調査 |
| test-writer | Sonnet | high | tests/ | テスト作成と Red の確認 |
| implementer | Sonnet | medium | src/（対象パス内） | 実装・リファクタ |
| implementer-lite | Haiku | low | src/（対象パス内） | simple タスクの実装 |
| reviewer | Opus | high | なし | 機械チェック後の差分レビュー |
| scribe | Haiku | low | notes/ | 要約・判断記録 |

モデルと effort は `harness/config.json` の `roles` と `escalation.ladder` で変えられます（制御層が `--model` / `--effort` で渡すので、そちらが優先されます）。

## 必要なもの

- Claude Code CLI（`claude -p` が動くこと。`--agent` / `--effort` / `--json-schema` / `--max-budget-usd` を使います）
- Python 3.14 以上（標準ライブラリのみ。`python3.14` コマンドで起動します）
  - 古い Python で起動すると、フックは終了コード 2 で書き込みを止めます（ガードが素通りにならないように）
  - フックのコマンドは `python3.14 ... || exit 2` です。python3.14 が見つからない場合やフックが例外で落ちた場合も、止める側に倒れます
- git（作業ツリーの差分取得に使います）
- テストランナーなど、プロジェクトの機械チェックに使うツール

## セットアップ

このフォルダで直接開発する場合:

```bash
cd harness-1st
bash setup.sh                 # claude-config/ → .claude/ に配置
mkdir -p src tests
git init && git add -A && git commit -m "harness"
```

既存プロジェクトに入れる場合:

```bash
bash install.sh /path/to/your-project   # claude-config/ は導入先の .claude/ に入る
```

詳しい手順は「既存プロジェクトへの導入手順」を参照してください。

どちらの場合も、最初に `harness/config.json` をプロジェクトに合わせます。

```jsonc
"paths": {
  "src":   ["src/"],          // 実装担当が書けるディレクトリ
  "tests": ["tests/"],        // テスト作成担当だけが書ける。承認後は凍結
  "frozen_extra": ["pytest.ini"],  // テスト設定など、テストと一緒に凍結したいファイル
  "frozen_names": ["conftest.py"], // 場所を問わず凍結するファイル名（src/ に置かれても検知）
  "frozen_sections": {             // ファイルの一部だけ凍結（依存の追加などは自由にできる）
    "pyproject.toml": ["tool.pytest"], "setup.cfg": ["tool:pytest"], "tox.ini": ["pytest"]
  }
},
"checks": {
  "test": {
    "cmd": "pytest -q", "no_tests_exit_codes": [5],
    "report": {"junit_arg": "--junitxml={path} -o junit_family=xunit2"},  // 結果の裏取り用。空なら終了コードだけで判定
    "expect_from_python_ast": true,  // 凍結テストを構文解析し、全件が実行されたかを確かめる（Python のみ）
    "allow_skips": false             // skip / xfail を失敗扱いにする
  },
  "cheat_patterns": ["\\bos\\._exit\\b", "..."],  // 実装コードの追加行に現れたら失敗にする書き方。空なら無効
  "typecheck": {"cmd": "mypy src"},
  "lint":      {"cmd": "ruff check ."},
  "build":     {"cmd": ""},           // 空ならスキップ
  "security":  {"cmd": "bandit -r src -q"},
  "coverage":  {"cmd": "pytest --cov=src -q | tail -1"}  // 出力の最後の数値を % として読む
}
```

設定後、`python3.14 harness/checks.py all` で機械チェックが動くことを確認してください。

## 既存プロジェクトへの導入手順

初めて入れるときは、小さな要件 1 つを作業ブランチで試してから本格的に使うのがおすすめです。

### 0. 前提

- `python3.14` と Claude Code CLI（`claude`）が入っていること（導入先プロジェクト自体の Python は 3.14 でなくてよい）
- 導入先が git 管理されていて、作業ツリーがきれいなこと（変更範囲の判定に git の差分を使うため）
- 作業ブランチを切っておく: `git switch -c try-harness`

python3.14 が無い状態で `.claude/settings.json` のフックを入れると、フックが止める側に倒れ、人の編集も含めてすべての書き込みが止まります。先に python3.14 を入れてください。

### 1. ハーネスを入れる

```bash
cd harness-1st
bash install.sh /path/to/your-project
```

- `harness/`、`.claude/`（中身は `claude-config/`）、`CLAUDE.md` がコピーされ、`.gitignore` に `.harness/` が追加されます
- 同じ名前のファイルが既にあると上書きせず、`*.harness` として横に置きます。
  特に `.claude/settings.json.harness` ができた場合は、フックの設定を必ず手で統合してください（フックが無いと書き込み制限が効きません）

### 2. `harness/config.json` をプロジェクトに合わせる

| 項目 | 合わせる内容 |
| --- | --- |
| `paths.src` / `paths.tests` | 実装とテストの実際のディレクトリ（例: `app/`、`tests/unit/`） |
| `checks.test.cmd` | 普段テストを流しているコマンド |
| `checks.typecheck` / `lint` / `build` | 使っていないものは `cmd` を空にするとスキップ |

Python 以外のプロジェクト（JS/TS など）では、次も変えます。

- `checks.test.report.junit_arg` を、そのテストツールの JUnit 出力の指定に変える（jest なら jest-junit など）
- `checks.test.expect_from_python_ast` を `false` にする
- `checks.cheat_patterns`、`paths.frozen_names`、`paths.frozen_sections` をその言語に合うものに差し替える

### 3. 機械チェックが通ることを確認する

```bash
cd /path/to/your-project
python3.14 harness/checks.py all
```

既存のテストが全部通る状態にしておきます。最初から落ちるテストがあると、失敗の原因がタスクなのか元からなのか区別できません。

### 4. 小さな要件で 1 周回す

`requirements/example.md` を参考に、半日で終わる程度の要件を書いて回します。
テスト承認で止まったら、テストの中身（受け入れ基準を満たしているか、異常系があるか）をここでしっかり確認します。

```bash
python3.14 harness/controller.py plan requirements/xxx.md
python3.14 harness/controller.py run
python3.14 harness/controller.py report   # 費用と試行回数
```

### 5. 定着させる

うまく回ったら `harness/`、`.claude/`、`CLAUDE.md` を導入先にコミットします。`.harness/`（実行中の状態）は git の管理外のままにします。

### 制限: テストをコンテナ内で実行する構成

`checks.test.cmd` を `docker compose run --rm app pytest -q` のようにテストをコンテナ内で動かす構成には、現在対応していません。
テストのレポートをホスト側の一時フォルダ（プロジェクトの外）に書かせているため、コンテナからは書けず、
ゲートが毎回「テストレポートが書かれていません」で失敗します。当面はテストをホスト側（venv など）で実行してください。

## 使い方

```bash
# 1. 要件を書く（requirements/example.md を参考に）
# 2. 分解・計画（Opus）→ 端末で承認
python3.14 harness/controller.py plan requirements/xxx.md

# 3. 実行。テスト承認とマージ承認のところで止まって聞かれる
python3.14 harness/controller.py run

# 状態・費用の確認
python3.14 harness/controller.py status
python3.14 harness/controller.py report
```

端末以外（CI など）で動かした場合、承認が必要な所で停止します。次のコマンドで承認・却下して `run` し直します。

```bash
python3.14 harness/controller.py approve plan
python3.14 harness/controller.py approve tests T1
python3.14 harness/controller.py reject tests T1 "異常系が足りない"
python3.14 harness/controller.py approve merge T1
```

## 1 タスクの流れ

| # | フェーズ | 人 | 担当 | 出口の機械チェック |
| --- | --- | --- | --- | --- |
| 1 | 計画 `plan` | 承認 | orchestrator | 全タスクに受け入れ基準・対象パスがあるか、依存先が存在するか |
| 2 | 調査 | 質問に回答 | investigator | — |
| 3 | テスト作成（Red） | — | test-writer | 既存テストが事前に通る / テスト以外を変えていない / 新テストが失敗する |
| 4 | テスト承認 | **承認（仕様確定）** | — | 承認時点で tests/ を凍結 |
| 5 | 実装（Green） | — | implementer-lite → implementer | テスト・型・lint・ビルド・改変検知・変更範囲 |
| 6 | リファクタ | — | implementer | 5 と同じ + カバレッジが下がらない |
| 7 | レビュー | — | reviewer | blocker / major があれば 5 に差し戻し |
| 8 | マージ判断 | **承認** | scribe（要約） | 5 と同じ + セキュリティ |
| 9 | 記録 | — | scribe | — |

## 昇格と停止条件

`harness/config.json` の `escalation` で変えられます。

- 実装は難易度に応じた段から始まる（simple → Haiku / low、normal → Sonnet / medium、hard → Sonnet / high）
- 各段で決めた回数失敗するか、同じエラーが 3 回続いたら次の段へ昇格
- 最上段でも失敗したら、オーケストレーターが原因を分析して停止（人に提案を出す）
- 実装担当が承認済みテストを変更したら即停止
- 実装担当が「テストが誤っている」と報告したら停止（実装担当には直させない）
- レビューの差し戻しが 2 回を超えたら、オーケストレーターが分析して停止
- タスクごとの予算（`budget.task_usd`）を超えたら停止

停止したタスクは、原因を確認して再開します。

```bash
python3.14 harness/controller.py unblock T1 --answers answers.md        # 調査の質問に回答して再開
python3.14 harness/controller.py unblock T1 --to tests                  # テストを作り直す
python3.14 harness/controller.py unblock T1 --to implement --feedback "〇〇の方針で"
```

## 対話セッションで使う場合

このフォルダで `claude` を起動して人が作業するときも、サブエージェント（implementer など）を呼べば
同じ書き込み制限が掛かります（フックは `agent_type` で担当を判別します）。

- `/harness-check` 機械チェックを実行して要約
- `/harness-status` タスクの状態と費用

人のメインセッション自体には制限を掛けていません。

## 案件ごとの差し替え

骨格はそのままに、`config.json` とテスト作成の指示を差し替えます。

| 案件 | テストの作り方 | 追加する機械チェック |
| --- | --- | --- |
| 新規開発 | 受け入れ基準から作る | API 契約テスト、E2E |
| 機能追加 | 受け入れ基準 + 影響範囲の回帰テスト | 影響範囲の既存テスト全件 |
| リファクタ | 原則作らない（既存テストが仕様） | 公開インターフェースの差分検知 |
| モダナイ | 既存挙動を記録する特性テスト | 新旧の出力差分の比較 |

## 注意点

- **シェル経由の書き込み制限はヒューリスティックです。** 最終的な防御線は機械チェックの改変検知と変更範囲チェックです
- **テストの終了コードは信用しません。** テスト対象のコードはテストランナーと同じプロセスで動くため、`os._exit(0)` などで
  「テストを走らせずに成功」を装えます。ゲートでは毎回ランダムな場所に JUnit レポートを書かせ、凍結したテストが全件実行され
  失敗・エラー・skip が 0 件であることを確かめます。テストの前には `__pycache__` を消し、偽のバイトコードが使われないようにします
- それでも、レポートを意図的に偽造するようなコードまでは機械では防ぎきれません。`cheat_patterns` とレビュー担当で拾います
- `frozen_names` / `frozen_sections` を入れる前に承認したテストは、従来どおり tests/ だけを改変検知します（ゲートの出力に注意が出ます）。
  テストを承認し直すと新しい検知対象に切り替わります
- 実装対象が pytest プラグインなど、実装コードで pytest を import するのが正当なプロジェクトでは `cheat_patterns` を調整してください
- 制御層は `--permission-mode acceptEdits` と、Bash を使う担当には `--allowedTools Bash` を付けて Claude Code を起動します。
  Docker Compose などのコンテナ内で動かし、本番の認証情報を置かないでください
- `.harness/` は git 管理外にしてください（`install.sh` は自動で .gitignore に追加します）
- 各タスクの差分は、タスク開始時の作業ツリー全体のスナップショット（git の tree）と比較します。HEAD やインデックスには触れません
- `git.auto_commit` を true にすると、マージ承認時に制御層がコミットします（エージェントはコミットできません）
- `--effort xhigh` が使えないモデルでは、`roles.orchestrator.plan_effort` を high にしてください

## ハーネス本体の開発ルール

`harness/` の Python コードは Python 3.14 を前提に、注釈を PEP 649 / PEP 749 の遅延評価のルールで書きます。

- `from __future__ import annotations` は書かない（3.14 では不要。PEP 749 で将来非推奨になる予定）
- 前方参照も引用符で囲まずに書く（`def f() -> Node:` のように、後で定義するクラスもそのまま書ける）
- 型は組み込みのジェネリクスと `|` で書く（`list[str]`、`dict[str, int]`、`Path | None`）。`typing.List` / `Optional` は使わない
- 実行時に注釈を読む必要があるときは `__annotations__` を直接触らず、`annotationlib.get_annotations()` を使う
- 外部ライブラリには依存しない（標準ライブラリのみ）

このルールは導入先プロジェクトのコードには適用しません（導入先のルールはそのプロジェクトの CLAUDE.md などで決めます）。
