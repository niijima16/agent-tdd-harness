---
description: 機械チェック（テスト・型・lint・ビルド、任意でセキュリティ）を実行して結果を要約する
argument-hint: "[--security] [--task <ID>]"
allowed-tools: Bash(python3.14 harness/checks.py:*)
---

次のコマンドを実行し、結果を要約してください。失敗があれば、どのチェックがなぜ失敗したかを出力の末尾から読み取って説明してください。
合否はこのコマンドの終了コードだけで判断し、あなたの判断で合格扱いにしないでください。

```
python3.14 harness/checks.py all $ARGUMENTS
```
