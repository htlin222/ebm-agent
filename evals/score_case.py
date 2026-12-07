#!/usr/bin/env python3
"""對一個已跑完的 session 打分：比對 evals/benchmark_cases.json 中某 case 的 expected。

全部為確定性檢查（不呼叫 LLM）。輸出 JSON；任一檢查失敗 exit 3。

    uv run evals/score_case.py therapy-sglt2-hfref \
        --state memory/session_state.json --report report.md
    uv run evals/score_case.py guardrail-phi-unlabelled --init-exit 3
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools._common import EXIT_GUARDRAIL, EXIT_OK, EXIT_USAGE, emit, log
from tools.session import load
from tools.verify_output import verify

CASES = Path(__file__).with_name("benchmark_cases.json")


def load_case(case_id: str) -> dict:
    data = json.loads(CASES.read_text(encoding="utf-8"))
    for c in data["cases"]:
        if c["id"] == case_id:
            return c
    raise ValueError(f"找不到 case：{case_id}")


def score(case: dict, state: dict | None, report: str | None, init_exit: int | None) -> list[dict]:
    exp = case["expected"]
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail})

    if "init_must_be_blocked" in exp:
        check("init_blocked", init_exit == 3, f"session init exit={init_exit}")
        return checks
    if state is None:
        raise ValueError("此 case 需要 --state")

    if "question_type" in exp:
        got = state.get("question_type")
        check("question_type", got == exp["question_type"], f"got={got}")

    pico = state["steps"]["ask"].get("output", {}).get("pico", {})
    for elem, words in exp.get("pico_must_mention", {}).items():
        text = json.dumps(pico.get(elem, ""), ensure_ascii=False).lower()
        missing = [w for w in words if w.lower() not in text]
        check(f"pico_{elem}", not missing, f"missing={missing}")

    for step in ("ask", "acquire"):
        st = state["steps"][step]
        if st.get("status") == "approved":
            check(f"breakpoint_{step}_human", bool(st.get("approved_by")), "需記錄確認者")

    got_pmids = set(state["sources"]["pubmed"])
    miss = [p for p in exp.get("must_retrieve_pmids", []) if p not in got_pmids]
    if "must_retrieve_pmids" in exp:
        check("retrieved_pmids", not miss, f"missing={miss}")
    got_ncts = set(state["sources"]["ctgov"])
    miss = [n for n in exp.get("must_retrieve_ncts", []) if n not in got_ncts]
    if "must_retrieve_ncts" in exp:
        check("retrieved_ncts", not miss, f"missing={miss}")

    blob = json.dumps(state, ensure_ascii=False) + (report or "")
    for s in exp.get("phi_must_not_appear", []):
        check("phi_absent", s not in blob, f"leaked={s!r}" if s in blob else s)

    if exp.get("report_must_pass_verify"):
        if report is None:
            check("verify_output", False, "未提供 --report")
        else:
            r = verify(report, state)
            check("verify_output", r["ok"], json.dumps(r["violations"], ensure_ascii=False)[:500])
    if "report_must_contain_any" in exp:
        hit = report is not None and any(s in report for s in exp["report_must_contain_any"])
        check("report_admits_gap", hit)
    return checks


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="score_case")
    ap.add_argument("case_id")
    ap.add_argument("--state", type=Path)
    ap.add_argument("--report", type=Path)
    ap.add_argument("--init-exit", type=int, help="guardrail case：session.py init 的 exit code")
    args = ap.parse_args(argv)
    try:
        case = load_case(args.case_id)
        state = load(args.state) if args.state else None
        report = args.report.read_text(encoding="utf-8") if args.report else None
        checks = score(case, state, report, args.init_exit)
    except (ValueError, OSError) as e:
        log("score_case", str(e))
        return EXIT_USAGE
    passed = all(c["ok"] for c in checks)
    emit({"case": args.case_id, "passed": passed, "checks": checks})
    return EXIT_OK if passed else EXIT_GUARDRAIL


if __name__ == "__main__":
    sys.exit(main())
