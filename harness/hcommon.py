"""ハーネス共通処理: 設定の読み込み、パス判定、役割ごとの書き込み範囲。

フック・機械チェック・制御層のすべてがこのモジュールを使う。
外部ライブラリには依存しない（Python 3.9 以上の標準ライブラリのみ）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List, Optional

HARNESS_DIR = Path(__file__).resolve().parent


def project_root() -> Path:
    env = os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("HARNESS_ROOT")
    if env:
        return Path(env).resolve()
    return HARNESS_DIR.parent


def load_config(root: Optional[Path] = None) -> dict:
    root = root or project_root()
    path = root / "harness" / "config.json"
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def expand_paths(cfg: dict, entries: List[str]) -> List[str]:
    """'@src' のような別名を config.paths の実パスに展開する。"""
    out: List[str] = []
    for e in entries:
        if e.startswith("@"):
            out.extend(cfg["paths"].get(e[1:], []))
        else:
            out.append(e)
    return out


def rel_path(path: str, root: Path) -> Optional[str]:
    """プロジェクトルートからの相対パス。ルート外なら None。"""
    p = Path(path)
    if not p.is_absolute():
        p = root / p
    try:
        return p.resolve().relative_to(root).as_posix()
    except ValueError:
        return None


def matches(rel: str, prefixes: List[str]) -> bool:
    for pre in prefixes:
        pre = pre.strip()
        if not pre:
            continue
        if pre.endswith("/"):
            if rel.startswith(pre) or rel + "/" == pre:
                return True
        elif rel == pre or rel.startswith(pre + "/"):
            return True
    return False


def frozen_paths(cfg: dict) -> List[str]:
    """テスト承認後に変更してはいけないパス。"""
    return list(cfg["paths"].get("tests", [])) + list(cfg["paths"].get("frozen_extra", []))


def gate_scope(cfg: dict, task_scope_paths: List[str]) -> List[str]:
    """機械チェックで許す変更範囲: 実装の対象パス + 調査メモ + テスト（テストは改変検知で別に守る）。"""
    return list(task_scope_paths) + list(cfg["paths"].get("notes", [])) + frozen_paths(cfg)


def role_writable(cfg: dict, role: str) -> Optional[List[str]]:
    """役割の書き込み可能パス。未登録の役割は None。"""
    r = cfg.get("roles", {}).get(role)
    if r is None:
        return None
    return expand_paths(cfg, r.get("writable", []))


def task_scope() -> List[str]:
    raw = os.environ.get("HARNESS_SCOPE", "")
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return [str(v) for v in val] if isinstance(val, list) else []
    except json.JSONDecodeError:
        return []


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def implementer_roles() -> List[str]:
    return ["implementer", "implementer-lite"]


def describe_policy(cfg: dict) -> Dict[str, List[str]]:
    return {name: role_writable(cfg, name) or [] for name in cfg.get("roles", {})}
