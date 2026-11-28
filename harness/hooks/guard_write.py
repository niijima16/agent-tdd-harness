#!/usr/bin/env python3.14
"""PreToolUse フック: Edit / Write / MultiEdit / NotebookEdit の書き込み先を役割ごとに制限する。

役割は stdin の agent_type（--agent 実行時やサブエージェント内で付く）か、
環境変数 HARNESS_ROLE から決める。どちらも無い場合は人が操作している
メインセッションとみなし、制限しない。

拒否するときは終了コード 2 で終了し、理由を stderr に出す（Claude にそのまま伝わる）。
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hcommon as hc  # noqa: E402


def deny(msg: str) -> None:
    print(f"[harness] 書き込み拒否: {msg}", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        sys.exit(0)

    role = data.get("agent_type") or os.environ.get("HARNESS_ROLE") or ""
    if not role:
        sys.exit(0)  # 人のメインセッション

    tool_input = data.get("tool_input") or {}
    target = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
    if not target:
        sys.exit(0)

    root = hc.project_root()
    cfg = hc.load_config(root)
    rel = hc.rel_path(target, root)
    if rel is None:
        deny(f"{target} はプロジェクト外です")

    if hc.matches(rel, cfg["paths"].get("harness_internal", [])):
        deny(f"{rel} はハーネス本体です。エージェントは変更できません")

    name = rel.split("/")[-1]
    if name in hc.frozen_names(cfg) and role != "test-writer":
        deny(f"{rel} は凍結対象のファイル名（{name}）です。置くだけでテストの動きを変えられるため、"
             f"テスト作成担当以外は作成・変更できません")

    writable = hc.role_writable(cfg, role)
    if writable is None:
        if cfg.get("unknown_role_policy", "deny") == "deny":
            deny(f"役割 '{role}' は harness/config.json に登録されていません")
        sys.exit(0)

    if not hc.matches(rel, writable):
        allowed = ", ".join(writable) if writable else "なし（読み取り専用）"
        deny(f"役割 '{role}' は {rel} に書き込めません。書き込み可能: {allowed}")

    if role in hc.implementer_roles():
        scope = hc.task_scope()
        if scope and not hc.matches(rel, scope):
            deny(f"{rel} はこのタスクの対象パス外です。対象: {', '.join(scope)}")

    sys.exit(0)


if __name__ == "__main__":
    main()
