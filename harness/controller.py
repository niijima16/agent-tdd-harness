#!/usr/bin/env python3.14
"""制御層: TDD ハーネスのフェーズ遷移・合否判定・昇格・停止をコードで決める。

LLM（Claude Code のエージェント）は各フェーズの作業と判断だけを担当し、
「次に何をするか」「合格したか」はこのファイルと checks.py が決める。

使い方（プロジェクトのルートで）:
    python3.14 harness/controller.py plan requirements/xxx.md   # 分解・計画（Opus）→ 人が承認
    python3.14 harness/controller.py run                        # 承認済み計画のタスクを順に実行
    python3.14 harness/controller.py status                     # 状態の一覧
    python3.14 harness/controller.py approve tests T1           # 端末外で承認する場合
    python3.14 harness/controller.py unblock T1 --to implement  # 停止したタスクを再開
    python3.14 harness/controller.py report                     # 担当・モデル別のコストと試行回数
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checks as ck  # noqa: E402
import hcommon as hc  # noqa: E402

ROOT = hc.project_root()
STATE = ROOT / ".harness"
PHASES = ["investigate", "tests", "approve_tests", "implement", "refactor", "review", "merge_gate", "record", "done"]


class Blocked(Exception):
    """人の判断が要る、または停止条件に当たった。"""


# ============================================================ JSON スキーマ

S_PLAN = {
    "type": "object",
    "properties": {
        "questions": {"type": "array", "items": {"type": "string"}},
        "tasks": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                "target_paths": {"type": "array", "items": {"type": "string"}},
                "difficulty": {"type": "string", "enum": ["simple", "normal", "hard"]},
                "difficulty_reason": {"type": "string"},
                "depends_on": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["id", "title", "goal", "acceptance_criteria", "target_paths", "difficulty", "depends_on"],
        }},
    },
    "required": ["questions", "tasks"],
}
S_INVESTIGATE = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "impact_paths": {"type": "array", "items": {"type": "string"}},
        "questions": {"type": "array", "items": {
            "type": "object",
            "properties": {"question": {"type": "string"}, "blocking": {"type": "boolean"}},
            "required": ["question", "blocking"]}},
    },
    "required": ["summary", "impact_paths", "questions"],
}
S_TESTS = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["done", "blocked"]},
        "test_files": {"type": "array", "items": {"type": "string"}},
        "cases": {"type": "array", "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "criterion": {"type": "string"}},
            "required": ["name", "criterion"]}},
        "summary": {"type": "string"},
    },
    "required": ["status", "test_files", "cases", "summary"],
}
S_IMPLEMENT = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["done", "test_suspect", "blocked"]},
        "summary": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["status", "summary"],
}
S_REVIEW = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes_requested"]},
        "findings": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "severity": {"type": "string", "enum": ["blocker", "major", "minor"]},
                "file": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["severity", "message"]}},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "findings", "summary"],
}
S_ANALYZE = {
    "type": "object",
    "properties": {
        "cause": {"type": "string", "enum": ["task_too_big", "test_wrong", "needs_decision", "environment", "other"]},
        "explanation": {"type": "string"},
        "recommendation": {"type": "string"},
    },
    "required": ["cause", "explanation", "recommendation"],
}
S_SUMMARY = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
}


# ============================================================ 状態

def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def plan_path() -> Path:
    return STATE / "plan.json"


def task_dir(tid: str) -> Path:
    return STATE / "tasks" / tid


def load_task(tid: str) -> dict:
    st = hc.read_json(task_dir(tid) / "state.json")
    if st is None:
        raise SystemExit(f"タスク {tid} の状態がありません")
    return st


def save_task(st: dict) -> None:
    hc.write_json(task_dir(st["id"]) / "state.json", st)


def log_event(tid: str, **kw) -> None:
    d = task_dir(tid) if tid else STATE
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "events.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now(), **kw}, ensure_ascii=False) + "\n")


def say(msg: str) -> None:
    print(msg, flush=True)


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def ask_yes_no(question: str) -> bool | None:
    """端末なら y/n を聞く。端末でなければ None（承認待ちで停止）。"""
    if not interactive():
        return None
    while True:
        ans = input(f"{question} [y/n] ").strip().lower()
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False


# ============================================================ Claude 呼び出し

def call_agent(cfg: dict, *, agent: str, prompt: str, schema: dict, st: dict | None,
               model: str | None = None, effort: str | None = None, phase: str = "") -> dict:
    """claude -p で 1 回エージェントを動かし、構造化出力を返す。

    返り値: {"ok": bool, "out": dict|None, "text": str, "cost": float}
    """
    role = cfg["roles"].get(agent, {})
    model = model or role.get("model", "sonnet")
    effort = effort or role.get("effort", "medium")
    ccfg = cfg["claude"]

    spent = st.get("cost_usd", 0.0) if st else 0.0
    remaining = float(cfg["budget"]["task_usd"]) - spent
    if remaining <= 0.05:
        raise Blocked(f"タスクの予算（{cfg['budget']['task_usd']} USD）を使い切りました")

    cmd = [ccfg.get("bin", "claude"), "-p", prompt,
           "--agent", agent, "--model", model, "--effort", effort,
           "--output-format", "json", "--json-schema", json.dumps(schema, ensure_ascii=False),
           "--permission-mode", ccfg.get("permission_mode", "acceptEdits"),
           "--max-turns", str(ccfg.get("max_turns", 80)),
           "--max-budget-usd", f"{remaining:.2f}",
           "--no-session-persistence"]
    if role.get("bash"):
        cmd += ["--allowedTools", "Bash"]
    cmd += list(ccfg.get("extra_args", []))

    env = dict(os.environ)
    env["HARNESS_ROLE"] = agent
    env["HARNESS_ROOT"] = str(ROOT)
    env["HARNESS_TASK"] = st["id"] if st else ""
    env["HARNESS_SCOPE"] = json.dumps(st.get("scope", []) if st else [])

    say(f"  → {agent}（{model} / {effort}）を実行中…")
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True,
                           timeout=int(ccfg.get("timeout_sec", 1800)))
        raw = p.stdout
    except subprocess.TimeoutExpired:
        raw, p = "", None
    dur = time.time() - t0

    data: dict = {}
    try:
        data = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        lines = [ln for ln in raw.splitlines() if ln.strip().startswith("{")]
        data = json.loads(lines[-1]) if lines else {}

    cost = float(data.get("total_cost_usd") or 0.0)
    out = data.get("structured_output")
    text = data.get("result") or (p.stderr if p else "タイムアウト") or ""
    ok = out is not None and not data.get("is_error", False)

    if st is not None:
        st["cost_usd"] = round(st.get("cost_usd", 0.0) + cost, 4)
        save_task(st)
    log_event(st["id"] if st else "", kind="agent", phase=phase, agent=agent, model=model, effort=effort,
              cost_usd=cost, seconds=round(dur, 1), ok=ok, turns=data.get("num_turns"),
              status=(out or {}).get("status") or (out or {}).get("verdict"))
    return {"ok": ok, "out": out, "text": text, "cost": cost}


# ============================================================ 計画

def cmd_plan(args) -> None:
    cfg = hc.load_config(ROOT)
    ensure_git()
    req = Path(args.requirement)
    if not req.exists():
        raise SystemExit(f"{req} がありません")
    STATE.mkdir(exist_ok=True)

    prompt = f"""次の要件を、TDD で 1 つずつ実装できるタスクに分解してください。

# 要件ファイル
{req.as_posix()}（Read で読んでください）

# 分解のルール
- 1 タスク = 1 回のテスト作成と実装で完結する大きさ。受け入れ基準はテストに落とせる具体的な文にする
- target_paths は実装で変更してよいパス（ファイルまたは末尾 / 付きのディレクトリ）。
  ソースの置き場所は {cfg['paths']['src']}
- difficulty: simple = 1 ファイルで完結する定型変更（マッピング、単純な CRUD、型や lint の修正など）、
  normal = 通常の実装、hard = 複数モジュールにまたがる・既存コードの読解が重い・設計判断を含む
- 要件だけでは決められない点があれば questions に入れ、tasks は空にする
- 既存のコードと notes/ を必要なだけ読んで判断する
"""
    res = call_agent(cfg, agent="orchestrator", prompt=prompt, schema=S_PLAN, st=None,
                     effort=cfg["roles"]["orchestrator"].get("plan_effort"), phase="plan")
    if not res["ok"]:
        raise SystemExit("計画を作れませんでした:\n" + res["text"])
    plan = res["out"]

    if plan["questions"]:
        qpath = STATE / "plan-questions.md"
        qpath.write_text("# 計画前の質問\n\n" + "\n".join(f"- {q}" for q in plan["questions"]) + "\n",
                         encoding="utf-8")
        say("要件について質問があります。要件ファイルに回答を追記して、もう一度 plan を実行してください。")
        for q in plan["questions"]:
            say(f"  - {q}")
        return

    problems = validate_plan(cfg, plan)
    if problems:
        raise SystemExit("計画が機械チェックを通りませんでした:\n" + "\n".join(f"  - {p}" for p in problems))

    plan_doc = {"requirement": req.as_posix(), "created": now(), "approved": False, "tasks": plan["tasks"]}
    hc.write_json(plan_path(), plan_doc)
    show_plan(plan_doc)
    ans = ask_yes_no("この計画を承認しますか？")
    if ans:
        approve_plan()
    elif ans is None:
        say("承認待ちです。内容を確認して `python3.14 harness/controller.py approve plan` を実行してください。")
    else:
        say("却下しました。要件ファイルを直して plan をやり直してください。")


def validate_plan(cfg: dict, plan: dict) -> list[str]:
    probs = []
    ids = [t["id"] for t in plan["tasks"]]
    if not ids:
        probs.append("タスクが 1 つもありません")
    if len(ids) != len(set(ids)):
        probs.append("タスク ID が重複しています")
    for t in plan["tasks"]:
        if not t["acceptance_criteria"]:
            probs.append(f"{t['id']}: 受け入れ基準がありません")
        if not t["target_paths"]:
            probs.append(f"{t['id']}: 対象パスがありません")
        for d in t["depends_on"]:
            if d not in ids:
                probs.append(f"{t['id']}: 依存先 {d} が存在しません")
        for pth in t["target_paths"]:
            if hc.matches(pth, cfg["paths"]["harness_internal"]) or hc.is_frozen(pth, cfg):
                probs.append(f"{t['id']}: 対象パス {pth} はテストまたはハーネス本体です")
            elif pth.rstrip("/").split("/")[-1] in hc.frozen_sections(cfg):
                say(f"  注意: {t['id']} の対象パス {pth} にはテスト設定が含まれます。"
                    f"テスト設定のセクションは凍結されており、変更すると改変検知で停止します")
    return probs


def show_plan(plan: dict) -> None:
    say("\n=== 計画 ===")
    for t in plan["tasks"]:
        dep = f"（依存: {', '.join(t['depends_on'])}）" if t["depends_on"] else ""
        say(f"[{t['id']}] {t['title']}  難易度={t['difficulty']} {dep}")
        say(f"    目的: {t['goal']}")
        for c in t["acceptance_criteria"]:
            say(f"    - {c}")
        say(f"    対象: {', '.join(t['target_paths'])}")
    say("")


def approve_plan() -> None:
    plan = hc.read_json(plan_path())
    if plan is None:
        raise SystemExit("計画がありません")
    plan["approved"] = True
    plan["approved_at"] = now()
    hc.write_json(plan_path(), plan)
    for t in plan["tasks"]:
        if not (task_dir(t["id"]) / "state.json").exists():
            save_task({"id": t["id"], "task": t, "phase": "investigate", "status": "pending",
                       "cost_usd": 0.0, "rung": None, "attempts": 0, "same_error": 0, "last_sig": "",
                       "review_round": 0, "feedback": "", "history": []})
    say("計画を承認しました。`python3.14 harness/controller.py run` で実行できます。")


# ============================================================ 各フェーズ

def set_phase(st: dict, phase: str, note: str = "") -> None:
    st["history"].append({"ts": now(), "from": st["phase"], "to": phase, "note": note})
    st["phase"] = phase
    save_task(st)
    log_event(st["id"], kind="phase", phase=phase, note=note)


def task_brief(st: dict) -> str:
    t = st["task"]
    crit = "\n".join(f"- {c}" for c in t["acceptance_criteria"])
    return f"""# タスク {t['id']}: {t['title']}
目的: {t['goal']}
受け入れ基準:
{crit}
対象パス（実装で変更してよい範囲）: {', '.join(t['target_paths'])}
"""


def section(title: str, body: str) -> str:
    return f"# {title}\n{body}" if body else ""


def gate_scope(cfg: dict, st: dict) -> list[str]:
    return hc.gate_scope(cfg, st["scope"])


def notes_file(st: dict) -> str:
    return f"{hc.load_config(ROOT)['paths']['notes'][0]}{st['id']}.md"


def phase_investigate(cfg: dict, st: dict) -> None:
    if not st.get("base"):
        st["base"] = ck.snapshot_tree(ROOT)
        st["scope"] = st["task"]["target_paths"]
        st["started_at"] = now()
        save_task(st)
    answers = st.get("answers", "")
    prompt = f"""{task_brief(st)}
このタスクの実装に必要な調査をしてください。
- 関係する既存コード、依存関係、影響範囲を調べる
- 調査結果を {notes_file(st)} に書く（後続の担当が読む。事実と根拠のファイルパスを中心に短く）
- 仕様として人が決めないと進められない点は questions に blocking=true で入れる
{section('人からの回答', answers)}"""
    res = call_agent(cfg, agent="investigator", prompt=prompt, schema=S_INVESTIGATE, st=st, phase="investigate")
    if not res["ok"]:
        raise Blocked("調査担当が結果を返せませんでした: " + res["text"][-500:])
    out = res["out"]
    hc.write_json(task_dir(st["id"]) / "investigation.json", out)
    blocking = [q["question"] for q in out["questions"] if q["blocking"]]
    if blocking:
        (task_dir(st["id"]) / "questions.md").write_text(
            "# 回答が必要な点\n\n" + "\n".join(f"- {q}" for q in blocking) + "\n", encoding="utf-8")
        raise Blocked("仕様の判断が必要です。.harness/tasks/{0}/questions.md に回答を書き、"
                      "`unblock {0} --answers <回答ファイル>` で再開してください:\n".format(st["id"])
                      + "\n".join(f"  - {q}" for q in blocking))
    set_phase(st, "tests")


def phase_tests(cfg: dict, st: dict) -> None:
    touched = [f for f in ck.changed_files(ROOT, st["base"]) if hc.matches(f, hc.frozen_paths(cfg))]
    base = ck.run_named(cfg, ROOT, "test", ok_codes=(0,) + ck.no_tests_codes(cfg)) if not touched else None
    if base is not None and not base.ok:
        raise Blocked("テストを書く前の時点で既存テストが失敗しています。先に直してください:\n"
                      + "\n".join(base.output.splitlines()[-30:]))

    feedback = st.get("feedback", "")
    for attempt in range(2):
        prompt = f"""{task_brief(st)}
受け入れ基準を満たすことを確かめるテストを書いてください（TDD の Red）。
- 調査メモ: {notes_file(st)}
- テストは {', '.join(cfg['paths']['tests'])} の下に置く。実装コードは書かない
- 受け入れ基準 1 つにつき最低 1 ケース。境界値と異常系も入れる
- テストは今の実装では失敗するはず。実行して失敗を確認してから終える
{section('やり直しの理由', feedback)}"""
        res = call_agent(cfg, agent="test-writer", prompt=prompt, schema=S_TESTS, st=st, phase="tests")
        if not res["ok"] or res["out"]["status"] != "done":
            raise Blocked("テスト作成担当が完了できませんでした: " + (res["out"] or {}).get("summary", res["text"])[-500:])

        scope = ck.scope_check(ROOT, st["base"], hc.frozen_paths(cfg) + cfg["paths"]["notes"], "scope(tests)")
        if not scope.ok:
            raise Blocked("テスト作成担当がテスト以外を変更しました: " + scope.output)
        red = ck.run_named(cfg, ROOT, "test")
        if red.ok:
            feedback = "書いたテストが今の実装で全部通ってしまいました。受け入れ基準を確かめられていません。"
            continue
        if getattr(red, "exit_code", 1) in ck.no_tests_codes(cfg):
            feedback = "テストが 1 件も収集されませんでした。配置場所と命名規則を確認してください。"
            continue
        hc.write_json(task_dir(st["id"]) / "tests.json", res["out"])
        (task_dir(st["id"]) / "tests.diff").write_text(
            ck.diff_text(ROOT, st["base"], hc.frozen_paths(cfg)), encoding="utf-8")
        st["feedback"] = ""
        set_phase(st, "approve_tests")
        return
    raise Blocked("Red を作れませんでした: " + feedback)


def phase_approve_tests(cfg: dict, st: dict) -> None:
    tests = hc.read_json(task_dir(st["id"]) / "tests.json", {})
    say(f"\n=== {st['id']} のテスト（ここで仕様が確定します）===")
    for c in tests.get("cases", []):
        say(f"  - {c['name']}: {c['criterion']}")
    say(f"  差分: .harness/tasks/{st['id']}/tests.diff")
    ans = ask_yes_no("このテストを承認しますか？")
    if ans is None:
        raise Blocked(f"テスト承認待ちです。差分を確認して `approve tests {st['id']}` "
                      f"または `reject tests {st['id']} \"理由\"` を実行してください")
    if not ans:
        reason = input("却下の理由（テスト作成担当に伝えます）: ").strip()
        reject_tests(st, reason)
        return
    approve_tests(cfg, st)


def approve_tests(cfg: dict, st: dict) -> None:
    st["frozen"] = ck.snapshot(cfg, ROOT)
    st["tests_approved_at"] = now()
    set_phase(st, "implement", "テスト承認・凍結")


def reject_tests(st: dict, reason: str) -> None:
    st["feedback"] = f"人がテストを却下しました。理由: {reason}"
    set_phase(st, "tests", "テスト却下")


def ladder(cfg: dict) -> list:
    return cfg["escalation"]["ladder"]


def phase_implement(cfg: dict, st: dict) -> None:
    esc = cfg["escalation"]
    if st.get("rung") is None:
        st["rung"] = esc["start_by_difficulty"].get(st["task"]["difficulty"], 1)
        st["attempts"] = 0
        st["same_error"] = 0
        save_task(st)

    while True:
        if st["rung"] >= len(ladder(cfg)):
            analyze_and_block(cfg, st, "実装が昇格の上限まで失敗しました")
        step = ladder(cfg)[st["rung"]]
        prompt = f"""{task_brief(st)}
承認済みのテストがすべて通るように実装してください（TDD の Green）。
- 調査メモ: {notes_file(st)}
- テスト（{', '.join(cfg['paths']['tests'])}）は承認済みの仕様です。変更・削除・skip をしてはいけません
- テストが間違っていると判断したら、直さずに status=test_suspect と理由を返して終了する
- 特定の入力だけを場合分けして通すような実装はしない
- 終える前にテストを実行して確認する
{section('前回までの失敗・指摘', st.get('feedback', ''))}"""
        res = call_agent(cfg, agent=step["agent"], prompt=prompt, schema=S_IMPLEMENT, st=st,
                         model=step["model"], effort=step["effort"], phase="implement")
        out = res["out"] or {}
        if out.get("status") == "test_suspect":
            raise Blocked(f"実装担当がテストの誤りを指摘しています（実装は止めました）:\n{out.get('reason') or out.get('summary')}\n"
                          f"テスト作成担当と確認してください。テストを直す場合は `unblock {st['id']} --to tests` で再開します")

        rep = ck.gate(cfg, ROOT, base=st["base"], frozen=st["frozen"], scope=gate_scope(cfg, st))
        tamper = [r for r in rep.results if r.name == "tamper" and not r.ok]
        if tamper:
            log_event(st["id"], kind="gate", phase="implement", ok=False, tamper=True)
            raise Blocked("実装担当が承認済みテストを変更しました。即停止します:\n" + tamper[0].output)
        log_event(st["id"], kind="gate", phase="implement", ok=rep.ok, rung=st["rung"],
                  failed=[r.name for r in rep.failed()])
        if rep.ok and out.get("status") == "done":
            st["feedback"] = ""
            set_phase(st, "refactor", f"Green（{step['agent']} / {step['model']} / {step['effort']}）")
            return

        sig = rep.signature() if not rep.ok else "agent-not-done"
        st["same_error"] = st["same_error"] + 1 if sig == st.get("last_sig") else 1
        st["last_sig"] = sig
        st["attempts"] += 1
        reason = rep.summary() if not rep.ok else f"担当が完了を報告しませんでした: {out.get('summary') or res['text'][-500:]}"
        st["feedback"] = reason
        if st["attempts"] >= step["attempts"] or st["same_error"] >= esc["same_error_limit"]:
            st["rung"] += 1
            st["attempts"] = 0
            st["same_error"] = 0
            say(f"  ↑ 昇格します（段 {st['rung']}）")
        save_task(st)


def phase_refactor(cfg: dict, st: dict) -> None:
    floor = ck.coverage_value(cfg, ROOT)
    st["coverage_floor"] = floor
    save_task(st)
    feedback = ""
    for _ in range(int(cfg["escalation"].get("refactor_attempts", 2))):
        prompt = f"""{task_brief(st)}
テストはすべて通っています。振る舞いを変えずにリファクタリングしてください（TDD の Refactor）。
- 重複の除去、命名、関数の分割など。対象パスの外は触らない
- テストは変更しない。終える前にテストを実行して確認する
- 直す所が無ければ何も変えずに status=done で終える
{section('前回の失敗', feedback)}"""
        res = call_agent(cfg, agent="implementer", prompt=prompt, schema=S_IMPLEMENT, st=st, phase="refactor")
        rep = ck.gate(cfg, ROOT, base=st["base"], frozen=st["frozen"], scope=gate_scope(cfg, st), coverage_floor=floor)
        log_event(st["id"], kind="gate", phase="refactor", ok=rep.ok, failed=[r.name for r in rep.failed()])
        if rep.ok and (res["out"] or {}).get("status") == "done":
            set_phase(st, "review")
            return
        if any(r.name == "tamper" for r in rep.failed()):
            raise Blocked("リファクタ中に承認済みテストが変更されました:\n" + rep.summary())
        feedback = rep.summary()
    raise Blocked("リファクタ後に機械チェックが通りません。差分を確認してください:\n" + feedback)


def phase_review(cfg: dict, st: dict) -> None:
    d = task_dir(st["id"])
    (d / "review.diff").write_text(ck.diff_text(ROOT, st["base"]), encoding="utf-8")
    changed = ck.changed_files(ROOT, st["base"])
    low = cfg["review"].get("low_risk_paths") or []
    model = effort = None
    if low and changed and all(hc.matches(f, low) for f in changed):
        model, effort = cfg["review"]["low_risk_model"], cfg["review"]["low_risk_effort"]

    prompt = f"""{task_brief(st)}
機械チェック（テスト・型・lint・ビルド・テスト改変検知・変更範囲）はすでに通っています。
それでは拾えない問題をレビューしてください。
- 差分: .harness/tasks/{st['id']}/review.diff（Read で読む）
- 承認済みテスト一覧: .harness/tasks/{st['id']}/tests.json
- 調査メモ: {notes_file(st)}
観点: 受け入れ基準とのずれ / テストの抜け穴 / 特定入力だけを通す抜け道の実装 / 設計方針との不一致 / セキュリティ
blocker と major は差し戻し、minor は記録のみ。指摘が無ければ verdict=approve。"""
    res = call_agent(cfg, agent="reviewer", prompt=prompt, schema=S_REVIEW, st=st, model=model, effort=effort,
                     phase="review")
    if not res["ok"]:
        raise Blocked("レビュー担当が結果を返せませんでした: " + res["text"][-500:])
    out = res["out"]
    hc.write_json(d / f"review-{st['review_round']}.json", out)
    serious = [f for f in out["findings"] if f["severity"] in ("blocker", "major")]
    st["minor_findings"] = st.get("minor_findings", []) + [f for f in out["findings"] if f["severity"] == "minor"]
    if not serious:
        set_phase(st, "merge_gate", "レビュー承認")
        return
    st["review_round"] += 1
    if st["review_round"] > cfg["escalation"]["max_review_rounds"]:
        analyze_and_block(cfg, st, "レビューの差し戻しが上限を超えました:\n" + fmt_findings(serious))
    st["feedback"] = "レビューで差し戻されました:\n" + fmt_findings(serious)
    set_phase(st, "implement", f"レビュー差し戻し {st['review_round']} 回目")


def fmt_findings(fs: list) -> str:
    return "\n".join(f"- [{f['severity']}] {f.get('file', '')} {f['message']}" for f in fs)


def phase_merge_gate(cfg: dict, st: dict) -> None:
    rep = ck.gate(cfg, ROOT, base=st["base"], frozen=st["frozen"], scope=gate_scope(cfg, st), security=True,
                  coverage_floor=st.get("coverage_floor"))
    log_event(st["id"], kind="gate", phase="merge_gate", ok=rep.ok, failed=[r.name for r in rep.failed()])
    if not rep.ok:
        raise Blocked("マージ前の機械チェックで失敗しました:\n" + rep.summary())

    d = task_dir(st["id"])
    if not (d / "summary.md").exists():
        res = call_agent(cfg, agent="scribe", phase="merge_gate", schema=S_SUMMARY, st=st, prompt=f"""{task_brief(st)}
このタスクの変更内容を、マージ判断をする人向けに日本語で要約してください（10 行以内）。
差分: .harness/tasks/{st['id']}/review.diff / 記録のみの指摘: {json.dumps(st.get('minor_findings', []), ensure_ascii=False)}
ファイルは書かず、summary に返すだけにしてください。""")
        summary = (res["out"] or {}).get("summary") or "（要約を作れませんでした。差分を直接確認してください）"
        (d / "summary.md").write_text(summary + "\n", encoding="utf-8")
    say(f"\n=== {st['id']} の変更要約 ===\n" + (d / "summary.md").read_text(encoding="utf-8"))
    say(f"差分: .harness/tasks/{st['id']}/review.diff  費用: {st['cost_usd']:.2f} USD")
    ans = ask_yes_no("マージ（取り込み）を承認しますか？")
    if ans is None:
        raise Blocked(f"マージ承認待ちです。`approve merge {st['id']}` で承認してください")
    if not ans:
        raise Blocked("人がマージを保留しました。必要なら `unblock {0} --to implement --feedback \"指示\"` で再開します"
                      .format(st["id"]))
    approve_merge(cfg, st)


def approve_merge(cfg: dict, st: dict) -> None:
    if cfg["git"].get("auto_commit"):
        subprocess.run(["git", "add", "-A", "--", "."], cwd=ROOT, check=True)
        subprocess.run(["git", "reset", "-q", "--", ".harness"], cwd=ROOT, check=True)
        subprocess.run(["git", "commit", "-m", f"harness({st['id']}): {st['task']['title']}"], cwd=ROOT, check=True)
    st["merged_at"] = now()
    set_phase(st, "record", "マージ承認")


def phase_record(cfg: dict, st: dict) -> None:
    notes_dir = cfg["paths"]["notes"][0]
    call_agent(cfg, agent="scribe", phase="record", schema=S_SUMMARY, st=st, prompt=f"""{task_brief(st)}
このタスクで決まったことを {notes_dir}decisions.md の末尾に追記してください（無ければ作る）。
- 見出し: 日付とタスク ID
- 人が回答した仕様判断、レビューで記録のみとした指摘、後続タスクへの注意点を箇条書きで
- 人の回答: {st.get('answers', '（なし）')}
- 記録のみの指摘: {json.dumps(st.get('minor_findings', []), ensure_ascii=False)}
追記した内容を summary に返してください。""")
    st["status"] = "done"
    set_phase(st, "done", "記録完了")


def analyze_and_block(cfg: dict, st: dict, why: str) -> None:
    res = call_agent(cfg, agent="orchestrator", phase="analyze", schema=S_ANALYZE, st=st, prompt=f"""{task_brief(st)}
このタスクが進まなくなりました。原因を分析して、人に次の手を提案してください。
状況: {why}
直近の失敗・指摘:
{st.get('feedback', '')[-4000:]}
参考: 調査メモ {notes_file(st)}、テスト一覧 .harness/tasks/{st['id']}/tests.json、イベント .harness/tasks/{st['id']}/events.jsonl""")
    out = res["out"] or {}
    hc.write_json(task_dir(st["id"]) / "analysis.json", out)
    raise Blocked(f"{why}\n\nオーケストレーターの分析（{out.get('cause', '不明')}）:\n{out.get('explanation', res['text'][-800:])}\n"
                  f"提案: {out.get('recommendation', '')}")


HANDLERS = {
    "investigate": phase_investigate, "tests": phase_tests, "approve_tests": phase_approve_tests,
    "implement": phase_implement, "refactor": phase_refactor, "review": phase_review,
    "merge_gate": phase_merge_gate, "record": phase_record,
}


# ============================================================ 実行

def ensure_git() -> None:
    p = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=ROOT, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit("git リポジトリではありません。`git init` してから使ってください")


def run_task(cfg: dict, st: dict) -> bool:
    say(f"\n##### {st['id']}: {st['task']['title']}（フェーズ: {st['phase']}）")
    st["status"] = "running"
    save_task(st)
    try:
        while st["phase"] != "done":
            HANDLERS[st["phase"]](cfg, st)
            st = load_task(st["id"])
        say(f"✔ {st['id']} 完了（{st['cost_usd']:.2f} USD）")
        return True
    except Blocked as e:
        st = load_task(st["id"])
        st["status"] = "blocked"
        st["blocked_reason"] = str(e)
        save_task(st)
        log_event(st["id"], kind="blocked", phase=st["phase"], reason=str(e)[:2000])
        say(f"\n■ {st['id']} は停止しました（フェーズ: {st['phase']}）\n{e}")
        return False


def cmd_run(args) -> None:
    cfg = hc.load_config(ROOT)
    ensure_git()
    plan = hc.read_json(plan_path())
    if not plan or not plan.get("approved"):
        raise SystemExit("承認済みの計画がありません。先に plan を実行してください")
    ids = [t["id"] for t in plan["tasks"]]
    if args.task:
        ids = [args.task]
    for tid in ids:
        st = load_task(tid)
        if st["status"] == "done":
            continue
        if st["status"] == "blocked":
            say(f"{tid} は停止中です。理由を確認して unblock してください:\n{st.get('blocked_reason', '')}")
            return
        deps = [d for d in st["task"]["depends_on"] if load_task(d)["status"] != "done"]
        if deps:
            say(f"{tid} は依存タスク {', '.join(deps)} の完了待ちです")
            return
        if not run_task(cfg, st):
            return
    say("\nすべてのタスクが完了しました。")


def cmd_status(args) -> None:
    plan = hc.read_json(plan_path())
    if not plan:
        say("計画がありません")
        return
    say(f"計画: {plan['requirement']}（{'承認済み' if plan.get('approved') else '未承認'}）")
    for t in plan["tasks"]:
        st = hc.read_json(task_dir(t["id"]) / "state.json")
        if not st:
            say(f"  {t['id']}: 未開始")
            continue
        say(f"  {t['id']}: {st['status']:<8} フェーズ={st['phase']:<13} 費用={st['cost_usd']:.2f} USD  {t['title']}")
        if st["status"] == "blocked":
            say("      " + st.get("blocked_reason", "").splitlines()[0])


def cmd_report(args) -> None:
    rows = {}
    for f in list(STATE.glob("tasks/*/events.jsonl")) + [STATE / "events.jsonl"]:
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            if e.get("kind") != "agent":
                continue
            k = (e["agent"], e["model"], e["effort"])
            r = rows.setdefault(k, {"calls": 0, "ok": 0, "cost": 0.0, "sec": 0.0})
            r["calls"] += 1
            r["ok"] += 1 if e.get("ok") else 0
            r["cost"] += e.get("cost_usd") or 0.0
            r["sec"] += e.get("seconds") or 0.0
    say(f"{'担当':<18}{'モデル':<8}{'effort':<8}{'回数':>5}{'成功':>5}{'費用USD':>10}{'時間(分)':>9}")
    for (a, m, ef), r in sorted(rows.items()):
        say(f"{a:<18}{m:<8}{ef:<8}{r['calls']:>5}{r['ok']:>5}{r['cost']:>10.2f}{r['sec'] / 60:>9.1f}")
    gates = {}
    for f in STATE.glob("tasks/*/events.jsonl"):
        for line in f.read_text(encoding="utf-8").splitlines():
            e = json.loads(line)
            if e.get("kind") == "gate" and e.get("phase") == "implement":
                g = gates.setdefault(f.parent.name, [0, 0])
                g[0] += 1
                g[1] += 1 if e.get("ok") else 0
    if gates:
        say("\nGreen までの試行回数（タスク別）")
        for tid, (n, ok) in sorted(gates.items()):
            say(f"  {tid}: {n} 回（合格 {ok}）")


def cmd_approve(args) -> None:
    cfg = hc.load_config(ROOT)
    if args.what == "plan":
        approve_plan()
        return
    if not args.task:
        raise SystemExit("タスク ID を指定してください")
    st = load_task(args.task)
    expected = {"tests": "approve_tests", "merge": "merge_gate"}[args.what]
    if st["phase"] != expected:
        raise SystemExit(f"{args.task} は {args.what} の承認待ちではありません（フェーズ: {st['phase']}）")
    if args.what == "tests":
        approve_tests(cfg, st)
    else:
        approve_merge(cfg, st)
    st = load_task(args.task)
    st["status"] = "pending"
    st.pop("blocked_reason", None)
    save_task(st)
    say(f"{args.task} を承認しました。`run` で続行します。")


def cmd_reject(args) -> None:
    st = load_task(args.task)
    if st["phase"] != "approve_tests":
        raise SystemExit(f"{args.task} はテスト承認待ちではありません")
    reject_tests(st, args.reason)
    st = load_task(args.task)
    st["status"] = "pending"
    st.pop("blocked_reason", None)
    save_task(st)
    say(f"{args.task} のテストを却下しました。`run` でテスト作成からやり直します。")


def cmd_unblock(args) -> None:
    st = load_task(args.task)
    if args.answers:
        st["answers"] = (st.get("answers", "") + "\n" + Path(args.answers).read_text(encoding="utf-8")).strip()
    if args.feedback:
        st["feedback"] = args.feedback
    if args.to:
        if args.to not in PHASES:
            raise SystemExit(f"フェーズは {', '.join(PHASES)} のいずれかです")
        if args.to in ("investigate", "tests"):
            st["frozen"] = None if args.to == "tests" else st.get("frozen")
        if args.to == "implement":
            st["rung"] = None
        st["history"].append({"ts": now(), "from": st["phase"], "to": args.to, "note": "unblock"})
        st["phase"] = args.to
    st["status"] = "pending"
    st.pop("blocked_reason", None)
    save_task(st)
    log_event(st["id"], kind="unblock", phase=st["phase"])
    say(f"{args.task} を再開可能にしました（フェーズ: {st['phase']}）。`run` で続行します。")


def main() -> None:
    ap = argparse.ArgumentParser(description="TDD マルチエージェント・ハーネスの制御層")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="要件を分解して計画を作る")
    p.add_argument("requirement")
    p = sub.add_parser("run", help="承認済み計画を実行する")
    p.add_argument("--task")
    sub.add_parser("status", help="状態を表示する")
    sub.add_parser("report", help="担当・モデル別の費用と試行回数")
    p = sub.add_parser("approve", help="承認（plan / tests / merge）")
    p.add_argument("what", choices=["plan", "tests", "merge"])
    p.add_argument("task", nargs="?")
    p = sub.add_parser("reject", help="テストを却下してやり直させる")
    p.add_argument("what", choices=["tests"])
    p.add_argument("task")
    p.add_argument("reason")
    p = sub.add_parser("unblock", help="停止したタスクを再開可能にする")
    p.add_argument("task")
    p.add_argument("--to", help="再開するフェーズ")
    p.add_argument("--answers", help="人の回答を書いたファイル")
    p.add_argument("--feedback", help="担当に伝える指示")
    args = ap.parse_args()
    {"plan": cmd_plan, "run": cmd_run, "status": cmd_status, "report": cmd_report, "approve": cmd_approve,
     "reject": cmd_reject, "unblock": cmd_unblock}[args.cmd](args)


if __name__ == "__main__":
    main()
