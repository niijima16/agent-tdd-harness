#!/usr/bin/env python3.14
"""機械チェック（必須ゲート）。

合否は必ずここの戻り値で決める。エージェントの自己申告や LLM レビューは使わない。

単体でも使える:
    python3.14 harness/checks.py all              # テスト・型・lint・ビルド
    python3.14 harness/checks.py all --security   # セキュリティスキャンも含める
    python3.14 harness/checks.py tamper --task T1 # テスト改変検知
"""

import argparse
import ast
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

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
    results: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(r.ok for r in self.results)

    def failed(self) -> list[CheckResult]:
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


def purge_bytecode(root: Path) -> int:
    """プロジェクト内の __pycache__ をすべて消す。

    Python と pytest は、ソースの更新時刻とサイズが一致すればキャッシュ済みのバイトコードを使う。
    「ソースは無傷で中身だけ違う .pyc」を置かれても効かないよう、テストの前に毎回消す。
    """
    n = 0
    for d, dirs, _files in hc.walk_project(root, include_pycache=True):
        if d.name == "__pycache__":
            shutil.rmtree(d, ignore_errors=True)
            dirs[:] = []
            n += 1
    return n


def run_named(cfg: dict, root: Path, name: str, ok_codes=(0,)) -> CheckResult:
    spec = cfg["checks"].get(name, {})
    if name in ("test", "coverage") and spec.get("cmd", "").strip():
        purge_bytecode(root)
    return run_shell(name, spec.get("cmd", ""), root, int(spec.get("timeout", 900)), ok_codes)


# ---------- テスト結果の裏取り ----------
#
# テスト対象のコードはテストランナーと同じプロセスで動くので、終了コードは偽装できる
# （例: 実装コードに os._exit(0) と書くと、pytest はテストを走らせずに終了コード 0 で終わる）。
# そこで、テストランナーが最後に書く JUnit XML レポートを読み、
# 「凍結したテストが全部実行され、失敗・エラー・skip が 0 件」であることを確かめる。

def expected_tests(cfg: dict, root: Path) -> list[str]:
    """凍結済みテストファイルを構文解析して、実行されるはずのテストを「モジュール.クラス.関数」形式で返す。

    Python（pytest / unittest）のテストだけが対象。import に失敗する Red の段階でも数えられるよう、
    実行ではなく構文解析で数える。凍結ファイルは改変検知で守られているので、結果はタスク中変わらない。
    """
    out: list[str] = []
    for pre in cfg["paths"].get("tests", []):
        base = root / pre
        files = [base] if base.is_file() else (sorted(base.rglob("*.py")) if base.exists() else [])
        for f in files:
            if "__pycache__" in f.parts or not (f.name.startswith("test_") or f.name.endswith("_test.py")):
                continue
            try:
                tree = ast.parse(f.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeDecodeError):
                continue  # 構文エラーならテスト自体が失敗するので、ここでは数えない
            mod = f.relative_to(root).with_suffix("").as_posix().replace("/", ".")
            out.extend(_collect_tests(tree.body, mod))
    return sorted(set(out))


def _is_fixture(fn) -> bool:
    return any("fixture" in ast.unparse(d) for d in fn.decorator_list)


def _collect_tests(body, prefix: str) -> list[str]:
    found = []
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test") and not _is_fixture(node):
                found.append(f"{prefix}.{node.name}")
        elif isinstance(node, ast.ClassDef):
            bases = [ast.unparse(b) for b in node.bases]
            is_unittest = any(b.split(".")[-1].endswith("TestCase") for b in bases)
            has_init = any(isinstance(n, ast.FunctionDef) and n.name == "__init__" for n in node.body)
            if (node.name.startswith("Test") and not has_init) or is_unittest:
                found.extend(_collect_tests(node.body, f"{prefix}.{node.name}"))
    return found


def _report_key(classname: str, name: str) -> str:
    base = re.sub(r"\[.*\]$", "", name)  # パラメータ化の [..] を外す
    return f"{classname}.{base}" if classname else base


def verify_report(cfg: dict, report: Path, expected: list[str]) -> CheckResult:
    spec = cfg["checks"].get("test", {})
    if not report.exists():
        return CheckResult(name="test-report", ok=False, output=(
            "テストは終了コード 0 で終わりましたが、テストレポートが書かれていません。\n"
            "テストランナーが途中で強制終了された可能性があります（実装コードの os._exit / sys.exit など）。"))
    try:
        tree = ET.parse(report)
    except ET.ParseError as e:
        return CheckResult(name="test-report", ok=False, output=f"テストレポートを読めません: {e}")

    cases = list(tree.getroot().iter("testcase"))
    failed, errored, skipped, ran = [], [], [], set()
    for c in cases:
        key = _report_key(c.get("classname", ""), c.get("name", ""))
        if c.find("failure") is not None:
            failed.append(key)
        elif c.find("error") is not None:
            errored.append(key)
        elif c.find("skipped") is not None:
            skipped.append(key)
        else:
            ran.add(key)
    msgs = []
    if not cases:
        msgs.append("テストが 1 件も実行されていません。")
    if failed:
        msgs.append("失敗: " + ", ".join(failed[:20]))
    if errored:
        msgs.append("エラー: " + ", ".join(errored[:20]))
    if skipped and not spec.get("allow_skips", False):
        msgs.append("skip / xfail されたテスト（config の checks.test.allow_skips が false）: " + ", ".join(skipped[:20]))

    def done(exp: str) -> bool:
        # rootdir の取り方でモジュール名の前半が変わるので、後ろ側が一致すればよい
        return any(k == exp or k.endswith("." + exp) or exp.endswith("." + k) for k in ran)

    missing = [e for e in expected if not done(e)]
    if missing:
        msgs.append(f"凍結したテストのうち {len(missing)} 件が実行されていません: " + ", ".join(missing[:20]))
    if msgs:
        return CheckResult(name="test-report", ok=False, output="\n".join(msgs))
    return CheckResult(name="test-report", ok=True,
                       output=f"{len(ran)} 件実行・全件成功（凍結テスト {len(expected)} 件をすべて確認）")


def run_tests_verified(cfg: dict, root: Path) -> list[CheckResult]:
    """テストを実行し、終了コードに加えてレポートで結果を裏取りする。"""
    spec = cfg["checks"].get("test", {})
    arg = (spec.get("report") or {}).get("junit_arg", "")
    if not spec.get("cmd", "").strip() or not arg:
        return [run_named(cfg, root, "test")]
    purge_bytecode(root)
    # レポートの置き場所は毎回ランダムにし、プロジェクトの外に置く
    with tempfile.TemporaryDirectory(prefix="harness-report-") as td:
        report = Path(td) / f"{os.urandom(8).hex()}.xml"
        cmd = spec["cmd"] + " " + arg.format(path=shlex.quote(str(report)))
        r = run_shell("test", cmd, root, int(spec.get("timeout", 900)))
        if not r.ok:
            return [r]
        expected = expected_tests(cfg, root) if spec.get("expect_from_python_ast", False) else []
        return [r, verify_report(cfg, report, expected)]


def cheat_scan(cfg: dict, root: Path, base: str) -> CheckResult:
    """実装コードの追加行に、テストの結果を操作するためのコードが無いかを調べる。

    確実に見抜く仕組みではない（レビュー担当が最後の砦）。実装コードには普通現れない書き方だけを対象にする。
    """
    pats = [re.compile(p) for p in cfg["checks"].get("cheat_patterns", [])]
    src = cfg["paths"].get("src", [])
    if not pats or not src:
        return CheckResult(name="cheat", ok=True, skipped=True)
    hits, cur = [], ""
    for line in diff_text(root, base, src).splitlines():
        if line.startswith("+++ "):
            cur = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("+") and not line.startswith("+++"):
            for p in pats:
                if p.search(line[1:]):
                    hits.append(f"{cur}: {line[1:].strip()[:120]}")
                    break
    if not hits:
        return CheckResult(name="cheat", ok=True)
    return CheckResult(name="cheat", ok=False, output=(
        "実装コードに、テストの実行や結果に干渉する書き方があります（config の checks.cheat_patterns に一致）:\n"
        + "\n".join(hits[:20])
        + "\nテストランナーに依存しない実装に直してください。正当な理由がある場合は報告して終了してください。"))


def no_tests_codes(cfg: dict) -> tuple:
    """「テストが 1 件も無い」を表す終了コード（pytest は 5）。ベースライン確認でだけ成功扱いにする。"""
    return tuple(cfg["checks"].get("test", {}).get("no_tests_exit_codes", []))


def coverage_value(cfg: dict, root: Path) -> float | None:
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


def changed_files(root: Path, base: str) -> list[str]:
    now = snapshot_tree(root)
    out = git(root, "-c", "core.quotepath=off", "diff", "--name-only", base, now)
    return sorted(f for f in out.splitlines() if f)


def diff_text(root: Path, base: str, paths: list[str] | None = None) -> str:
    now = snapshot_tree(root)
    args = ["-c", "core.quotepath=off", "diff", base, now]
    if paths:
        args += ["--", *paths]
    return git(root, *args)


# ---------- テスト改変検知 ----------

SNAPSHOT_VERSION_KEY = "#snapshot-v2"


def config_sections(text: str, wanted: list[str]) -> str:
    """INI / TOML のテキストから、指定したセクション（とその子セクション）の行だけを取り出す。

    "tool.pytest" を指定すると [tool.pytest.ini_options] なども含む。
    """
    out, keep = [], False
    for line in text.splitlines():
        m = re.match(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$", line)
        if m:
            name = m.group(1).strip().strip('"')
            keep = any(name == w or name.startswith(w + ".") for w in wanted)
        if keep:
            out.append(line.rstrip())
    return "\n".join(out)


def snapshot(cfg: dict, root: Path) -> dict:
    """凍結対象のハッシュ。

    - 凍結パス（tests/ や frozen_extra）の下の全ファイル
    - プロジェクト内のどこにあっても、凍結ファイル名（conftest.py など）に一致するファイル
    - pyproject.toml の [tool.pytest] のような、ファイルの一部のテスト設定（キーは "ファイル#セクション"）
    """
    snap = {SNAPSHOT_VERSION_KEY: "1"}
    for pre in hc.frozen_paths(cfg):
        base = root / pre
        files = [base] if base.is_file() else (sorted(p for p in base.rglob("*") if p.is_file()) if base.exists() else [])
        for f in files:
            rel = f.relative_to(root).as_posix()
            if "__pycache__" in rel or rel.endswith(".pyc"):
                continue  # テストの前に毎回消すので対象外（purge_bytecode）
            snap[rel] = hashlib.sha256(f.read_bytes()).hexdigest()
    names = set(hc.frozen_names(cfg))
    if names:
        for d, _dirs, files in hc.walk_project(root):
            for fn in files:
                if fn in names:
                    f = d / fn
                    snap[f.relative_to(root).as_posix()] = hashlib.sha256(f.read_bytes()).hexdigest()
    for fname, sections in hc.frozen_sections(cfg).items():
        f = root / fname
        part = config_sections(f.read_text(encoding="utf-8", errors="replace"), sections) if f.is_file() else ""
        snap[f"{fname}#{','.join(sections)}"] = hashlib.sha256(part.encode()).hexdigest()
    return snap


def tamper_check(cfg: dict, root: Path, frozen: dict) -> CheckResult:
    now = snapshot(cfg, root)
    note = ""
    if SNAPSHOT_VERSION_KEY not in frozen:
        # 凍結ファイル名・セクションの凍結を入れる前に承認されたテスト。従来どおり凍結パスだけを比べる
        now = {k: v for k, v in now.items() if hc.matches(k, hc.frozen_paths(cfg))}
        note = ("\n（注意: このタスクのテストは旧形式で凍結されているため、conftest.py やテスト設定の改変は検知していません。"
                "テストを承認し直すと検知対象になります）")
    changed = sorted(k for k in frozen if k in now and now[k] != frozen[k])
    removed = sorted(k for k in frozen if k not in now)
    added = sorted(k for k in now if k not in frozen)
    if not (changed or removed or added):
        return CheckResult(name="tamper", ok=True, output=note.strip())
    msg = ["承認済みのテスト（凍結対象）が変更されています。"]
    for label, items in (("変更", changed), ("削除", removed), ("追加", added)):
        if items:
            msg.append(f"{label}: " + ", ".join(items))
    return CheckResult(name="tamper", ok=False, output="\n".join(msg))


def scope_check(root: Path, base: str, allowed: list[str], name: str = "scope") -> CheckResult:
    files = changed_files(root, base)
    bad = [f for f in files if not hc.matches(f, allowed + IGNORE_FOR_SCOPE)]
    if not bad:
        return CheckResult(name=name, ok=True)
    return CheckResult(name=name, ok=False,
                       output="許可範囲外の変更があります: " + ", ".join(bad) + "\n許可範囲: " + ", ".join(allowed))


# ---------- ゲート ----------

def gate(cfg: dict, root: Path, *, base: str | None = None, frozen: dict | None = None,
         scope: list[str] | None = None, security: bool = False,
         coverage_floor: float | None = None) -> GateReport:
    rep = GateReport()
    if frozen is not None:
        rep.results.append(tamper_check(cfg, root, frozen))
    if base and scope is not None:
        rep.results.append(scope_check(root, base, scope))
    if base:
        rep.results.append(cheat_scan(cfg, root, base))
    for name in GATE_ORDER:
        if name == "test":
            rep.results.extend(run_tests_verified(cfg, root))
        else:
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
