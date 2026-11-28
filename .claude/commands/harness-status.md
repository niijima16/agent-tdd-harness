---
description: ハーネスのタスク状態と、担当・モデル別の費用を表示する
allowed-tools: Bash(python3.14 harness/controller.py status), Bash(python3.14 harness/controller.py report)
---

次の 2 つを実行し、停止中のタスクがあれば理由と、人が次にすべきこと（approve / reject / unblock）を短くまとめてください。

```
python3.14 harness/controller.py status
python3.14 harness/controller.py report
```
