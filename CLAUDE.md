# このリポジトリのルール（TDD ハーネス）

このリポジトリは TDD マルチエージェント・ハーネスで開発します。通常は端末で
`python3.14 harness/controller.py` を使い、制御層がエージェントを順に起動します。

## 原則
- 流れはコードが決める。フェーズの順番・差し戻し・昇格・停止は harness/controller.py が持つ
- 合否は機械チェックが決める。`python3.14 harness/checks.py` の終了コード以外で合格扱いにしない
- 判断はオーケストレーター、作業は担当エージェント
- テストは仕様。承認後のテストは実装担当が変更してはいけない
- harness/、.claude/、claude-config/、.harness/、CLAUDE.md はエージェントが変更しない

## 担当と書き込み範囲
| 担当 | モデル / effort | 書き込み範囲 |
| --- | --- | --- |
| orchestrator | opus / high | なし |
| investigator | sonnet / high | notes/ |
| test-writer | sonnet / high | tests/ |
| implementer | sonnet / medium | src/（タスクの対象パス内） |
| implementer-lite | haiku / low | src/（タスクの対象パス内） |
| reviewer | opus / high | なし |
| scribe | haiku / low | notes/ |

書き込み範囲は .claude/settings.json のフック（harness/hooks/）で強制されます。
パスの実体は harness/config.json の `paths` で変更できます。

## 対話セッションで使う場合
人がこのリポジトリで Claude Code を対話的に使うときも、サブエージェントを呼べば同じ書き込み制限が掛かります。
- 実装の前後で `/harness-check` を実行し、機械チェックの結果で判断する
- 状態の確認は `/harness-status`
