#!/usr/bin/env python3
"""Session 狀態機：memory/session_state.json 的唯一寫入者。

職責：
1. 建立 session：問題先過 phi_scrubber，strict 攔截時拒絕建立（PHI 不出本機）。
2. 記錄每一步輸出，並強制 5A 順序與醫師中斷點（ask、acquire 必須 approved 才能往下）。
3. 收集「可被引用的原始資料」：PubMed 文章、ClinicalTrials.gov 試驗、stats_calc 結果。
   verify_output 只認這裡登記過的來源。

CLI（stdin 皆可 pipe）：
    echo "65歲男性糖尿病合併心衰竭，SGLT2i 能否降低住院？" | session.py init
    session.py set-step ask < ask_output.json          # 寫入 PICO／檢索式，狀態 → pending_review
    session.py approve ask --by "Dr. Lin"              # 醫師確認（中斷點）
    session.py require ask                             # 未 approved → exit 3
    pubmed_client.py fetch --pmids 1,2 | session.py add-sources
    stats_calc.py therapy --cer .2 --eer .15 | session.py add-sources --label "HF hospitalisation"
    session.py show

所有指令接受 --state PATH（預設 memory/session_state.json）。
exit code：0 成功、1 使用錯誤、3 護欄攔截（PHI 殘留、順序錯誤、未經確認）。
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import phi_scrubber
from tools._common import (
    EXIT_GUARDRAIL,
    EXIT_OK,
    EXIT_USAGE,
    REPO_ROOT,
    GuardrailError,
    emit,
    log,
    read_stdin_json,
)

TOOL = "session"
SCHEMA_VERSION = 1
DEFAULT_STATE = REPO_ROOT / "memory" / "session_state.json"
STEPS = ("ask", "acquire", "appraise", "apply", "assess")
BREAKPOINTS = ("ask", "acquire")  # 必須醫師 approve 才能進下一步
QUESTION_TYPES = ("therapy", "diagnosis", "prognosis", "etiology")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- 純函式（可測）


def new_session(question_raw: str) -> dict:
    scrubbed = phi_scrubber.scrub(question_raw)
    if phi_scrubber.has_residual_risk(scrubbed):
        raise GuardrailError("問題文字疑似含未標籤姓名，請先人工去識別化後再建立 session")
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": uuid.uuid4().hex[:12],
        "created_at": _now(),
        "question": {
            "text": scrubbed.text.strip(),
            "deidentified": True,
            "phi_counts": scrubbed.counts,
        },
        "question_type": None,
        "steps": {s: {"status": "not_started"} for s in STEPS},
        "sources": {"pubmed": {}, "ctgov": {}, "stats": []},
        "log": [{"at": _now(), "event": "init"}],
    }


def _prev_step(step: str) -> str | None:
    i = STEPS.index(step)
    return STEPS[i - 1] if i else None


def _is_cleared(state: dict, step: str) -> bool:
    st = state["steps"][step]["status"]
    return st == "approved" if step in BREAKPOINTS else st in ("done", "approved")


def require(state: dict, step: str) -> None:
    if step not in STEPS:
        raise ValueError(f"未知步驟：{step}")
    if not _is_cleared(state, step):
        need = "醫師 approve" if step in BREAKPOINTS else "完成"
        raise GuardrailError(f"步驟 {step} 目前狀態為 {state['steps'][step]['status']}，需先{need}")


def set_step(state: dict, step: str, output: dict) -> dict:
    if step not in STEPS:
        raise ValueError(f"未知步驟：{step}")
    prev = _prev_step(step)
    if prev:
        require(state, prev)
    if step == "ask":
        qt = output.get("question_type")
        if qt not in QUESTION_TYPES:
            raise ValueError(f"ask 輸出需含 question_type ∈ {QUESTION_TYPES}")
        state["question_type"] = qt
    if step == "acquire":
        _validate_acquire(state, output)
    if step == "appraise":
        _validate_appraise(state, output)
    if step == "apply":
        output = _validate_apply(state, output)
    status = "pending_review" if step in BREAKPOINTS else "done"
    state["steps"][step] = {"status": status, "output": output, "updated_at": _now()}
    # 上游改動 → 下游全部作廢，避免用舊確認放行新內容
    for later in STEPS[STEPS.index(step) + 1 :]:
        if state["steps"][later]["status"] != "not_started":
            state["steps"][later] = {"status": "stale", "reason": f"{step} 已更新"}
    state["log"].append({"at": _now(), "event": f"set-step {step} → {status}"})
    return state


def _validate_acquire(state: dict, output: dict) -> None:
    """候選清單中的 PMID / NCT 必須已登記於 sources（先抓資料，才能列清單）。"""
    unknown = []
    for c in output.get("candidates", []):
        pmid, nct = c.get("pmid"), c.get("nct_id")
        if pmid and str(pmid) not in state["sources"]["pubmed"]:
            unknown.append(f"PMID {pmid}")
        if nct and nct not in state["sources"]["ctgov"]:
            unknown.append(nct)
        if not pmid and not nct:
            raise ValueError(f"候選項目缺 pmid 或 nct_id：{c}")
    if unknown:
        raise GuardrailError(f"候選清單含未經工具抓取的來源：{unknown}")


def _validate_apply(state: dict, output: dict) -> dict:
    """醫師版與病人版兩份報告都要有，且各自以對應 audience 通過 verify_output。"""
    from tools import verify_output  # 延遲 import：verify_output 也 import session

    reports = output.get("reports") or {}
    missing = [a for a in verify_output.AUDIENCES if not (reports.get(a) or {}).get("markdown")]
    if missing:
        raise ValueError(f"apply 輸出缺少報告：{missing}（需 reports.clinician、reports.patient）")
    results = {
        a: verify_output.verify(reports[a]["markdown"], state, a) for a in verify_output.AUDIENCES
    }
    failed = {a: r["violations"] for a, r in results.items() if not r["ok"]}
    if failed:
        detail = "；".join(f"{a}: {[v['check'] for v in vs]}" for a, vs in failed.items())
        raise GuardrailError(f"報告未通過護欄 {detail}")
    return {**output, "verify": results}


def _norm(s: str) -> str:
    return " ".join(s.split()).casefold()


def _validate_appraise(state: dict, output: dict) -> None:
    """評讀對象必須在納入清單內；每個 support_quote 必須逐字出現在該來源原文中。"""
    included = {str(x).upper() for x in state["steps"]["acquire"].get("included", [])}
    problems = []
    for st in output.get("studies", []):
        ref = str(st.get("ref", "")).upper()
        if ref not in included:
            problems.append(f"{ref or '(缺 ref)'} 不在醫師確認的納入清單")
            continue
        if ref.startswith("NCT"):
            corpus = _norm(json.dumps(state["sources"]["ctgov"].get(ref, {}), ensure_ascii=False))
        else:
            a = state["sources"]["pubmed"].get(ref, {})
            corpus = _norm(f"{a.get('title', '')} {a.get('abstract', '')}")
        for d in st.get("domains", []):
            quote = d.get("support_quote")
            if quote and _norm(quote) not in corpus:
                problems.append(f"{ref} / {d.get('name')}：support_quote 未在原文中找到")
    if problems:
        raise GuardrailError("評讀佐證無法對回原文：" + "；".join(problems))


def approve(state: dict, step: str, by: str, note: str = "", decisions: dict | None = None) -> dict:
    if step not in BREAKPOINTS:
        raise ValueError(f"只有中斷點 {BREAKPOINTS} 需要 approve")
    cur = state["steps"][step]
    if cur["status"] != "pending_review":
        raise GuardrailError(f"{step} 狀態為 {cur['status']}，不是 pending_review")
    if not by.strip():
        raise ValueError("approve 必須記錄確認者（--by）")
    cur.update(status="approved", approved_by=by, approved_at=_now(), note=note)
    if step == "acquire":
        # 醫師最終納入清單；未指定則沿用候選清單中 decision == include 者
        included = (decisions or {}).get("included")
        if included is None:
            included = [
                str(c.get("pmid") or c.get("nct_id"))
                for c in cur["output"].get("candidates", [])
                if c.get("decision", "include") == "include"
            ]
        cur["included"] = included
    state["log"].append({"at": _now(), "event": f"approve {step} by {by}"})
    return state


def reject(state: dict, step: str, by: str, reason: str) -> dict:
    if step not in BREAKPOINTS:
        raise ValueError(f"只有中斷點 {BREAKPOINTS} 可 reject")
    state["steps"][step].update(status="rejected", rejected_by=by, reason=reason, at=_now())
    state["log"].append({"at": _now(), "event": f"reject {step}: {reason}"})
    return state


def add_sources(state: dict, payload: dict, label: str = "") -> list[str]:
    """吃 pubmed_client / ctgov_client / stats_calc 的原始 stdout JSON。回傳新增的 id。"""
    tool = payload.get("tool")
    result = payload.get("result")
    added: list[str] = []
    if tool == "pubmed_client" and payload.get("action") == "fetch":
        for a in result["articles"]:
            state["sources"]["pubmed"][a["pmid"]] = a
            added.append(f"PMID {a['pmid']}")
    elif tool == "ctgov_client" and payload.get("action") == "get":
        state["sources"]["ctgov"][result["nct_id"]] = result
        added.append(result["nct_id"])
    elif tool == "ctgov_client" and payload.get("action") == "search":
        for s in result["studies"]:
            state["sources"]["ctgov"].setdefault(s["nct_id"], s)
            added.append(s["nct_id"])
    elif tool == "stats_calc":
        sid = f"S{len(state['sources']['stats']) + 1}"
        state["sources"]["stats"].append({"id": sid, "label": label, "result": result})
        added.append(sid)
    elif tool == "scopus_client":
        raise ValueError(
            "Scopus 結果不可直接登記為來源（僅作檢索輔助）；"
            "請先 pipe 給 pubmed_client fetch，以 PubMed 摘要登記"
        )
    else:
        raise ValueError(
            "無法辨識的來源；只接受 pubmed_client fetch、ctgov_client get/search、stats_calc"
        )
    state["log"].append({"at": _now(), "event": f"add-sources {tool}: {len(added)}"})
    return added


# ---------------------------------------------------------------- I/O


def load(path: Path) -> dict:
    if not path.is_file():
        raise ValueError(f"找不到 session 檔：{path}（請先 session.py init）")
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"session schema 版本不符：{state.get('schema_version')}")
    return state


def save(state: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog=TOOL, description="EBM session 狀態機")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--force", action="store_true", help="覆寫既有 session")
    sp = sub.add_parser("set-step")
    sp.add_argument("step", choices=STEPS)
    a = sub.add_parser("approve")
    a.add_argument("step", choices=BREAKPOINTS)
    a.add_argument("--by", required=True)
    a.add_argument("--note", default="")
    a.add_argument("--include", help="acquire：逗號分隔的最終納入 PMID/NCT（覆寫候選清單判斷）")
    r = sub.add_parser("reject")
    r.add_argument("step", choices=BREAKPOINTS)
    r.add_argument("--by", required=True)
    r.add_argument("--reason", required=True)
    rq = sub.add_parser("require")
    rq.add_argument("step", choices=STEPS)
    ad = sub.add_parser("add-sources")
    ad.add_argument("--label", default="")
    sub.add_parser("show")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "init":
            if args.state.exists() and not args.force:
                raise ValueError(f"{args.state} 已存在；用 --force 覆寫")
            raw = sys.stdin.read()
            if not raw.strip():
                raise ValueError("請由 stdin 提供臨床問題")
            state = new_session(raw)
            save(state, args.state)
            emit(
                {
                    "tool": TOOL,
                    "action": "init",
                    "session_id": state["session_id"],
                    "question": state["question"],
                }
            )
            return EXIT_OK

        state = load(args.state)
        if args.cmd == "set-step":
            payload = read_stdin_json()
            if not isinstance(payload, dict):
                raise ValueError("set-step 需由 stdin 提供 JSON 物件")
            set_step(state, args.step, payload)
        elif args.cmd == "approve":
            decisions = {"included": args.include.split(",")} if args.include else None
            approve(state, args.step, args.by, args.note, decisions)
        elif args.cmd == "reject":
            reject(state, args.step, args.by, args.reason)
        elif args.cmd == "require":
            require(state, args.step)
            emit({"tool": TOOL, "action": "require", "step": args.step, "ok": True})
            return EXIT_OK
        elif args.cmd == "add-sources":
            payload = read_stdin_json()
            if not isinstance(payload, dict):
                raise ValueError("add-sources 需由 stdin 提供工具輸出 JSON")
            added = add_sources(state, payload, args.label)
            save(state, args.state)
            emit({"tool": TOOL, "action": "add-sources", "added": added})
            return EXIT_OK
        elif args.cmd == "show":
            emit(state)
            return EXIT_OK
        save(state, args.state)
        emit(
            {
                "tool": TOOL,
                "action": args.cmd,
                "steps": {k: v["status"] for k, v in state["steps"].items()},
            }
        )
        return EXIT_OK
    except ValueError as e:
        log(TOOL, str(e))
        return EXIT_USAGE
    except GuardrailError as e:
        log(TOOL, f"護欄攔截：{e}")
        return EXIT_GUARDRAIL


if __name__ == "__main__":
    sys.exit(main())
