"""ハーネス共通処理: 設定の読み込み、パス判定、役割ごとの書き込み範囲。

フック・機械チェック・制御層のすべてがこのモジュールを使う。
外部ライブラリには依存しない（Python 3.14 以上の標準ライブラリのみ）。

注釈は PEP 649 / PEP 749 の遅延評価を前提にする:
- `from __future__ import annotations` は書かない（PEP 749 で将来非推奨になる）
- 前方参照も引用符で囲まずにそのまま書く
- 型は組み込みのジェネリクス（list[str]）と `X | None` を使い、typing.List / Optional は使わない
- 実行時に注釈を読むときは `__annotations__` を直接触らず `annotationlib.get_annotations()` を使う
"""

import json
import os
import sys
from pathlib import Path

REQUIRED_PYTHON = (3, 14)

if sys.version_info < REQUIRED_PYTHON:
    # フックから呼ばれた場合も終了コード 2 にして「止める側」に倒す。
    # 0 や 1 で抜けると Claude Code は書き込みを止めないため、古い Python でガードが素通りになる。
    print(f"[harness] Python {REQUIRED_PYTHON[0]}.{REQUIRED_PYTHON[1]} 以上が必要です"
          f"（実行中: {sys.version.split()[0]}）。python3.14 で実行してください", file=sys.stderr)
    sys.exit(2)

HARNESS_DIR = Path(__file__).resolve().parent


def project_root() -> Path:
    env = os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("HARNESS_ROOT")
    if env:
        return Path(env).resolve()
    return HARNESS_DIR.parent


def load_config(root: Path | None = None) -> dict:
    root = root or project_root()
    path = root / "harness" / "config.json"
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def expand_paths(cfg: dict, entries: list[str]) -> list[str]:
    """'@src' のような別名を config.paths の実パスに展開する。"""
    out: list[str] = []
    for e in entries:
        if e.startswith("@"):
            out.extend(cfg["paths"].get(e[1:], []))
        else:
            out.append(e)
    return out


def rel_path(path: str, root: Path) -> str | None:
    """プロジェクトルートからの相対パス。ルート外なら None。"""
    p = Path(path)
    if not p.is_absolute():
        p = root / p
    try:
        return p.resolve().relative_to(root).as_posix()
    except ValueError:
        return None


def matches(rel: str, prefixes: list[str]) -> bool:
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


def frozen_paths(cfg: dict) -> list[str]:
    """テスト承認後に変更してはいけないパス。"""
    return list(cfg["paths"].get("tests", [])) + list(cfg["paths"].get("frozen_extra", []))


def frozen_names(cfg: dict) -> list[str]:
    """場所を問わず凍結するファイル名（conftest.py など、置いただけでテストの動きを変えられるもの）。"""
    return list(cfg["paths"].get("frozen_names", []))


def frozen_sections(cfg: dict) -> dict[str, list[str]]:
    """ファイルの一部（テスト設定のセクション）だけを凍結する指定。例: {"pyproject.toml": ["tool.pytest"]}"""
    return dict(cfg["paths"].get("frozen_sections", {}))


def is_frozen(rel: str, cfg: dict) -> bool:
    """凍結対象のパスか（凍結パスの下にある、または凍結ファイル名と一致する）。"""
    return matches(rel, frozen_paths(cfg)) or rel.rstrip("/").split("/")[-1] in frozen_names(cfg)


# プロジェクト内を走査するときに入らないディレクトリ
SKIP_DIRS = {".git", ".harness", "node_modules", ".venv", "venv", "env", ".tox", ".nox",
             ".mypy_cache", ".pytest_cache", ".ruff_cache", "__pycache__"}


def walk_project(root: Path, *, include_pycache: bool = False):
    """(ディレクトリ, サブディレクトリ名, ファイル名) を返す os.walk。重い・無関係なディレクトリは飛ばす。"""
    skip = SKIP_DIRS - ({"__pycache__"} if include_pycache else set())
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if x not in skip)
        yield Path(d), dirs, sorted(files)


def gate_scope(cfg: dict, task_scope_paths: list[str]) -> list[str]:
    """機械チェックで許す変更範囲: 実装の対象パス + 調査メモ + テスト（テストは改変検知で別に守る）。"""
    return list(task_scope_paths) + list(cfg["paths"].get("notes", [])) + frozen_paths(cfg)


def role_writable(cfg: dict, role: str) -> list[str] | None:
    """役割の書き込み可能パス。未登録の役割は None。"""
    r = cfg.get("roles", {}).get(role)
    if r is None:
        return None
    return expand_paths(cfg, r.get("writable", []))


def task_scope() -> list[str]:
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


def implementer_roles() -> list[str]:
    return ["implementer", "implementer-lite"]


def describe_policy(cfg: dict) -> dict[str, list[str]]:
    return {name: role_writable(cfg, name) or [] for name in cfg.get("roles", {})}
