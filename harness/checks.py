#!/usr/bin/env python3
"""機械チェック（必須ゲート）。

合否は必ずここの戻り値で決める。エージェントの自己申告や LLM レビューは使わない。

単体でも使える:
    python3 harness/checks.py all              # テスト・型・lint・ビルド
    python3 harness/checks.py all --security   # セキュリティスキャンも含める
    python3 harness/checks.py tamper --task T1 # テスト改変検知
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hcommon as hc  # noqa: E402

GATE_ORDER = ["test", "typecheck", "lint", "build"]
IGNORE_FOR_SCOPE = [".harness/"]


@dataclass
class CheckResult:
    name: str
    ok: bool
    skipped: bool = False
    output: str = ""
    seconds: float = 0.0

    def line(self) -> str:
        mark = "SKIP" if self.skipped else ("PASS" if self.ok else "FAIL")
        return f"[{mark}] {self.name} ({self.seconds:.1f}s)"


@dataclass
class GateReport:
    results: List[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results)

    def failed(self) -> List[CheckResult]:
        return [r for r in self.results if not r.ok]

    def summary(self, tail_lines: int = 60) -> str:
        lines = [r.line() for r in self.results]
        for r in self.failed():
            tail = "\n".join(r.output.strip().splitlines()[-tail_lines:])
            lines.append(f"\n--- {r.name} の出力（末尾）---\n{tail}")
        return "\n".join(lines)

    def signature(self) -> str:
        """同じ失敗が続いているかを判定するための指紋。数値や時間は除いて比較する。"""
        parts = []
        for r in self.failed():
            tail = "\n".join(r.output.strip().splitlines()[-20:])
            tail = re.sub(r"\d+(\.\d+)?", "N", tail)
            parts.append(r.name + ":" + tail)
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]

    def to_dict(self) -> dict:
        return {"ok": self.ok, "results": [asdict(r) for r in self.results]}


def run_shell(name: str, cmd: str, root: Path, timeout: int, ok_codes=(0,)) -> CheckResult:
    if not cmd.strip():
        return CheckResult(name=name, ok=True, skipped=True)
    start = time.time()
    try:
        p = subprocess.run(cmd, shell=True, cwd=root, capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "") + (p.stderr or "")
        r = CheckResult(name=name, ok=p.returncode in ok_codes, output=out, seconds=time.time() - start)
        r.exit_code = p.returncode  # type: ignore[attr-defined]
        return r
    except subprocess.TimeoutExpired:
        return CheckResult(name=name, ok=False, output=f"タイムアウト（{timeout} 秒）", seconds=time.time() - start)


def run_named(cfg: dict, root: Path, name: str, ok_codes=(0,)) -> CheckResult:
    spec = cfg["checks"].get(name, {})
    return run_shell(name, spec.get("cmd", ""), root, int(spec.get("timeout", 900)), ok_codes)


def no_tests_codes(cfg: dict) -> tuple:
    """「テストが 1 件も無い」を表す終了コード（pytest は 5）。ベースライン確認でだけ成功扱いにする。"""
    return tuple(cfg["checks"].get("test", {}).get("no_tests_exit_codes", []))


def coverage_value(cfg: dict, root: Path) -> Optional[float]:
    """coverage コマンドの出力から最後に現れる数値をカバレッジ（%）として読む。"""
    r = run_named(cfg, root, "coverage")
    if r.skipped or not r.ok:
        return None
    nums = re.findall(r"(\d+(?:\.\d+)?)\s*%?", r.output)
    return float(nums[-1]) if nums else None


# ---------- git ----------

def git(root: Path, *args: str) -> str:
    p = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} が失敗しました: {p.stderr.strip()}")
    return p.stdout


def snapshot_tree(root: Path) -> str:
    """作業ツリー全体（未追跡ファイルを含み、.gitignore 対象は除く）を git の tree として記録する。

    一時的なインデックスを使うので、本物のインデックス・HEAD・作業ツリーには一切触れない。
    コミットされていない前タスクの変更があっても、タスク開始時点との差分を正確に取れる。
    """
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(td) / "index"))
        has_head = subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=root,
                                  capture_output=True).returncode == 0
        if has_head:
            subprocess.run(["git", "read-tree", "HEAD"], cwd=root, env=env, check=True, capture_output=True)
        subprocess.run(["git", "add", "-A", "--", "."], cwd=root, env=env, check=True, capture_output=True)
        subprocess.run(["git", "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--", ".harness"],
                       cwd=root, env=env, check=True, capture_output=True)
        p = subprocess.run(["git", "write-tree"], cwd=root, env=env, check=True, capture_output=True, text=True)
        return p.stdout.strip()


def changed_files(root: Path, base: str) -> List[str]:
    now = snapshot_tree(root)
    out = git(root, "-c", "core.quotepath=off", "diff", "--name-only", base, now)
    return sorted(f for f in out.splitlines() if f)


def diff_text(root: Path, base: str, paths: Optional[List[str]] = None) -> str:
    now = snapshot_tree(root)
    args = ["-c", "core.quotepath=off", "diff", base, now]
    if paths:
        args += ["--", *paths]
    return git(root, *args)


# ---------- テスト改変検知 ----------

def snapshot(cfg: dict, root: Path) -> dict:
    """凍結対象パスの全ファイルのハッシュ。"""
    snap = {}
    for pre in hc.frozen_paths(cfg):
        base = root / pre
        files = [base] if base.is_file() else (sorted(p for p in base.rglob("*") if p.is_file()) if base.exists() else [])
        for f in files:
            rel = f.relative_to(root).as_posix()
            if "__pycache__" in rel or rel.endswith(".pyc"):
                continue
            snap[rel] = hashlib.sha256(f.read_bytes()).hexdigest()
    return snap


def tamper_check(cfg: dict, root: Path, frozen: dict) -> CheckResult:
    now = snapshot(cfg, root)
    changed = sorted(k for k in frozen if k in now and now[k] != frozen[k])
    removed = sorted(k for k in frozen if k not in now)
    added = sorted(k for k in now if k not in frozen)
    if not (changed or removed or added):
        return CheckResult(name="tamper", ok=True)
    msg = ["承認済みのテスト（凍結対象）が変更されています。"]
    for label, items in (("変更", changed), ("削除", removed), ("追加", added)):
        if items:
            msg.append(f"{label}: " + ", ".join(items))
    return CheckResult(name="tamper", ok=False, output="\n".join(msg))


def scope_check(root: Path, base: str, allowed: List[str], name: str = "scope") -> CheckResult:
    files = changed_files(root, base)
    bad = [f for f in files if not hc.matches(f, allowed + IGNORE_FOR_SCOPE)]
    if not bad:
        return CheckResult(name=name, ok=True)
    return CheckResult(name=name, ok=False,
                       output="許可範囲外の変更があります: " + ", ".join(bad) + "\n許可範囲: " + ", ".join(allowed))


# ---------- ゲート ----------

def gate(cfg: dict, root: Path, *, base: Optional[str] = None, frozen: Optional[dict] = None,
         scope: Optional[List[str]] = None, security: bool = False,
         coverage_floor: Optional[float] = None) -> GateReport:
    rep = GateReport()
    if frozen is not None:
        rep.results.append(tamper_check(cfg, root, frozen))
    if base and scope is not None:
        rep.results.append(scope_check(root, base, scope))
    for name in GATE_ORDER:
        rep.results.append(run_named(cfg, root, name))
    if coverage_floor is not None:
        cov = coverage_value(cfg, root)
        if cov is not None:
            ok = cov + 1e-9 >= coverage_floor
            rep.results.append(CheckResult(name="coverage", ok=ok,
                                           output=f"カバレッジ {cov:.2f}%（基準 {coverage_floor:.2f}%）"))
    if security:
        rep.results.append(run_named(cfg, root, "security"))
    return rep


def main() -> None:
    ap = argparse.ArgumentParser(description="ハーネスの機械チェック")
    ap.add_argument("what", choices=["all", "tamper", "scope"], nargs="?", default="all")
    ap.add_argument("--task", help="タスク ID（tamper / scope 用）")
    ap.add_argument("--security", action="store_true")
    args = ap.parse_args()

    root = hc.project_root()
    cfg = hc.load_config(root)
    task = None
    if args.task:
        task = hc.read_json(root / ".harness" / "tasks" / args.task / "state.json")
        if task is None:
            sys.exit(f"タスク {args.task} の状態が見つかりません")

    if args.what == "tamper":
        if not task or not task.get("frozen"):
            sys.exit("凍結済みのテストがありません（テスト承認前）")
        rep = GateReport([tamper_check(cfg, root, task["frozen"])])
    elif args.what == "scope":
        if not task:
            sys.exit("--task が必要です")
        rep = GateReport([scope_check(root, task["base"], hc.gate_scope(cfg, task["scope"]))])
    else:
        rep = gate(cfg, root, base=task.get("base") if task else None,
                   frozen=task.get("frozen") if task else None,
                   scope=hc.gate_scope(cfg, task["scope"]) if task else None, security=args.security)
    print(rep.summary())
    sys.exit(0 if rep.ok else 1)


if __name__ == "__main__":
    main()
