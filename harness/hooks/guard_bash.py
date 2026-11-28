#!/usr/bin/env python3.14
"""PreToolUse フック: Bash 経由の書き込みを役割ごとに制限する（ヒューリスティック）。

シェル経由の書き込みをすべて見抜くことはできない。最終的な防御線は
機械チェックの「テスト改変検知」と「変更範囲チェック」で、このフックは
早い段階で止めてエージェントに方針を伝えるためのもの。
"""

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hcommon as hc  # noqa: E402

# 書き込み・破壊につながる操作
WRITE_PAT = re.compile(
    r"(?<![<>&\d])>{1,2}(?!&)"           # リダイレクト（2>&1 等は除外済み）
    r"|\btee\b|\bsed\s+(-[a-zA-Z]*i|--in-place)|\bperl\s+-[a-zA-Z]*i"
    r"|\bmv\b|\bcp\b|\brm\b|\brmdir\b|\bunlink\b|\btruncate\b|\btouch\b|\bchmod\b|\bln\b"
    r"|\bgit\s+(checkout|restore|stash|reset|clean|rm|mv|apply|am|cherry-pick|revert|merge|rebase)\b"
    r"|\bpatch\b|\bdd\b"
)
# どの役割にも許さない操作
ALWAYS_DENY = re.compile(
    r"\bgit\s+(commit|push|tag)\b|\bgit\s+reset\s+--hard\b|\bgit\s+clean\b"
    r"|\bsudo\b|\bcurl\b[^|]*\|\s*(ba|z)?sh\b"
)
HARMLESS_REDIRECTS = re.compile(r"\d?>&\d|\d?>\s*/dev/null|&>\s*/dev/null")


def deny(msg: str) -> None:
    print(f"[harness] コマンド拒否: {msg}", file=sys.stderr)
    sys.exit(2)


def mentions(cmd: str, prefixes) -> list:
    hits = []
    for p in prefixes:
        p = p.strip().rstrip("/")
        if p and re.search(r"(^|[\s'\"=/.])" + re.escape(p) + r"(/|\b|$)", cmd):
            hits.append(p)
    return hits


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError:
        sys.exit(0)

    role = data.get("agent_type") or os.environ.get("HARNESS_ROLE") or ""
    if not role:
        sys.exit(0)  # 人のメインセッション

    cmd = (data.get("tool_input") or {}).get("command", "")
    if not cmd:
        sys.exit(0)

    if ALWAYS_DENY.search(cmd):
        deny("コミット・プッシュ・強制リセット・sudo などはエージェントに許可していません。必要なら報告して終了してください")

    root = hc.project_root()
    cfg = hc.load_config(root)
    stripped = HARMLESS_REDIRECTS.sub(" ", cmd)
    writes = bool(WRITE_PAT.search(stripped))
    if not writes:
        sys.exit(0)

    writable = hc.role_writable(cfg, role)
    if not writable:
        deny(f"役割 '{role}' はシェルからファイルを変更できません（読み取り専用）")

    internal = mentions(stripped, cfg["paths"].get("harness_internal", []))
    if internal:
        deny(f"ハーネス本体（{', '.join(internal)}）に触れる変更操作は禁止です")

    protected = [p for p in hc.frozen_paths(cfg) + cfg["paths"].get("src", []) + cfg["paths"].get("notes", [])
                 if not hc.matches(p if p.endswith("/") else p, writable)]
    if role != "test-writer":
        protected += hc.frozen_names(cfg)
    hit = mentions(stripped, protected)
    if hit:
        deny(f"役割 '{role}' は {', '.join(hit)} を変更できません。書き込み可能: {', '.join(writable)}")

    sys.exit(0)


if __name__ == "__main__":
    main()
