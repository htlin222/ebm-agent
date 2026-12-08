#!/usr/bin/env python3
"""自動 runner：用 LLM adapter 照 workflows/ 跑 5A，遇中斷點就停。

目前涵蓋：
- ask：LLM 產出 PICO／檢索式 → runner 以 pubmed_client 試跑取得命中數 → set-step → 🛑 停。
- acquire：runner **確定性地**執行醫師核可的檢索並登記來源 → 初篩採 map-reduce：
  一次一篇送 LLM 產出候選卡（map），去重、NCT 連結、PRISMA 計數由程式完成（reduce）→ 🛑 停。

防幻覺設計：LLM 從頭到尾看不到也不需要輸入任何 PMID / NCT；候選卡的 ID 由 runner 依抓回的
原始資料填入，因此候選清單不可能出現捏造的文獻。appraise 之後的步驟尚未自動化（見 README Roadmap）。

CLI：
    uv run agent/runner.py ask
    uv run tools/session.py approve ask --by "Dr. X"
    uv run agent/runner.py acquire --retmax 50 --max-screen 30
    uv run tools/session.py approve acquire --by "Dr. X"

LLM 設定見 agent/llm_adapter.py（EBM_LLM_PROVIDER / EBM_LLM_MODEL …）。
exit code：0 停在中斷點、1 使用／設定錯誤、2 外部服務失敗、3 護欄攔截。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.llm_adapter import Completer, completer_from_env, extract_json
from tools import session
from tools._common import (
    EXIT_EXTERNAL,
    EXIT_GUARDRAIL,
    EXIT_OK,
    EXIT_USAGE,
    REPO_ROOT,
    ExternalServiceError,
    GuardrailError,
    emit,
    log,
)
from tools.ctgov_client import CTGovClient, NotFound
from tools.pubmed_client import PubMedClient

TOOL = "runner"
WORKFLOWS = REPO_ROOT / "workflows"
EXCLUSION_REASONS = (
    "wrong_population",
    "wrong_intervention",
    "wrong_comparator",
    "wrong_outcome",
    "wrong_design",
    "duplicate",
    "not_primary_research",
    "other",
)
DECISIONS = ("include", "exclude", "uncertain")
PUBLISHED_REF_TYPES = ("RESULT", "DERIVED")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- prompts


def system_prompt() -> str:
    soul = (REPO_ROOT / "SOUL.md").read_text(encoding="utf-8")
    return (
        soul + "\n\n## Runner 模式\n\n"
        "你由自動 runner 呼叫，**不能**執行任何工具；檢索、抓原文、寫入 session 都由 runner 做。"
        "你只負責 runner 指派的那一個推理子任務，並且只輸出一個 JSON 物件，不要有其他文字。"
    )


def ask_prompt(state: dict) -> str:
    wf = (WORKFLOWS / "1_ask.md").read_text(encoding="utf-8")
    return (
        f"以下是 workflow `1_ask`：\n\n{wf}\n\n---\n\n"
        "你的子任務：完成上面的步驟 2–6"
        "（問題類型、PICO、PubMed／Scopus／ClinicalTrials.gov 檢索式）。"
        "步驟 1、7、8 由 runner 執行，`pubmed_count` 與 `pubmed_query_translation` 不要填。"
        "只輸出符合「輸出格式」的 JSON 物件。\n\n"
        f"已去識別化的臨床問題：\n{state['question']['text']}\n"
    )


def _record_view(kind: str, rec: dict) -> dict:
    """送給 LLM 的單筆資料；刻意不含 PMID / NCT，讓模型無從抄寫或捏造 ID。"""
    if kind == "article":
        keys = ("title", "journal", "year", "publication_types", "abstract")
    else:
        keys = (
            "brief_title",
            "official_title",
            "study_type",
            "phases",
            "allocation",
            "masking",
            "overall_status",
            "enrollment",
            "conditions",
            "interventions",
            "primary_outcomes",
        )
    return {k: rec.get(k) for k in keys}


def screen_prompt(state: dict, kind: str, rec: dict) -> str:
    ask = state["steps"]["ask"]["output"]
    label = "文章（PubMed 標題與摘要）" if kind == "article" else "試驗登錄（ClinicalTrials.gov）"
    return (
        "子任務：workflow `2_acquire` 步驟 5 的初篩（map 階段，一次一篇）。"
        "只依下列這一筆資料判斷，不要參考其他研究或你的記憶。\n\n"
        f"question_type：{state['question_type']}\n"
        f"PICO：{json.dumps(ask.get('pico', {}), ensure_ascii=False)}\n\n"
        f"{label}：\n{json.dumps(_record_view(kind, rec), ensure_ascii=False, indent=1)}\n\n"
        "納入標準 = PICO 吻合 + 研究設計符合 question_type。只輸出 JSON 物件：\n"
        '{"design": "SR/MA | RCT | cohort | case-control | cross-sectional | ...",\n'
        ' "pico_match": {"P": bool, "I": bool, "C": bool, "O": bool},\n'
        f' "decision": {" | ".join(DECISIONS)},\n'
        f' "exclusion_reason": 僅 exclude 時填，擇一：{", ".join(EXCLUSION_REASONS)},\n'
        ' "note": "一句話理由"}'
    )


# ---------------------------------------------------------------- LLM 呼叫與驗證


def _llm_json(llm: Completer, system: str, prompt: str, check) -> dict:
    """要求 JSON；格式不符時把錯誤回饋給模型重試一次，仍失敗 → GuardrailError。"""
    err = ""
    for _ in range(2):
        text = llm(system, prompt if not err else f"{prompt}\n\n上一次輸出不合格：{err}。請修正。")
        try:
            out = extract_json(text)
            check(out)
            return out
        except (GuardrailError, ValueError) as e:
            err = str(e)
    raise GuardrailError(f"LLM 輸出兩次皆不合格：{err}")


def check_ask(out: dict) -> None:
    if out.get("question_type") not in session.QUESTION_TYPES:
        raise ValueError(f"question_type 需為 {session.QUESTION_TYPES}")
    pico = out.get("pico")
    if not isinstance(pico, dict) or not all(k in pico for k in ("P", "I", "O")):
        raise ValueError("pico 需含 P、I、O")
    if not str((out.get("search_strategy") or {}).get("pubmed", "")).strip():
        raise ValueError("search_strategy.pubmed 不可為空")


def check_card(out: dict) -> None:
    if out.get("decision") not in DECISIONS:
        raise ValueError(f"decision 需為 {DECISIONS}")
    if out["decision"] == "exclude" and out.get("exclusion_reason") not in EXCLUSION_REASONS:
        raise ValueError(f"exclude 需附 exclusion_reason ∈ {EXCLUSION_REASONS}")
    pm = out.get("pico_match")
    if not isinstance(pm, dict) or not all(isinstance(v, bool) for v in pm.values()):
        raise ValueError("pico_match 需為 {P,I,C,O: bool}")


# ---------------------------------------------------------------- ask


def run_ask(state: dict, llm: Completer, pubmed: PubMedClient, force: bool = False) -> dict:
    if state["steps"]["ask"]["status"] == "approved" and not force:
        raise GuardrailError("ask 已經醫師確認；要重做請加 --force（下游步驟會變 stale）")
    out = _llm_json(llm, system_prompt(), ask_prompt(state), check_ask)
    ss = out["search_strategy"]
    for key in ("pubmed_count", "pubmed_query_translation"):  # 只信 runner 實際試跑的結果
        ss.pop(key, None)
    try:
        r = pubmed.search(ss["pubmed"], retmax=0)
        ss["pubmed_count"], ss["pubmed_query_translation"] = r["count"], r["query_translation"]
        if r["count"] == 0 and ss.get("pubmed_broad"):
            ss["pubmed_broad_count"] = pubmed.search(ss["pubmed_broad"], retmax=0)["count"]
    except ExternalServiceError as e:
        log(TOOL, f"試跑失敗：{e}")
        out.setdefault("open_questions", []).append("PubMed 命中數未取得（外部服務失敗）")
    session.set_step(state, "ask", out)
    return out


# ---------------------------------------------------------------- acquire：檢索（確定性）


def retrieve(
    state: dict, pubmed: PubMedClient, ctgov: CTGovClient, retmax: int
) -> tuple[list[str], list[str], list[dict]]:
    """執行已核可的檢索並登記來源。回傳 (本次 PMID, 本次 NCT, searches 紀錄)。"""
    ss = state["steps"]["ask"]["output"]["search_strategy"]
    searches: list[dict] = []
    pmids: list[str] = []
    for key in ("pubmed", "pubmed_broad"):
        term = ss.get(key)
        if not term:
            continue
        r = pubmed.search(term, retmax=retmax)
        searches.append(
            {
                "source": "pubmed",
                "query": term,
                "count": r["count"],
                "retrieved": len(r["pmids"]),
                "run_at": _now(),
            }
        )
        pmids = r["pmids"]
        if pmids:
            break  # 主檢索式有結果就不跑放寬版
    if pmids:
        arts = pubmed.fetch(pmids)
        session.add_sources(
            state,
            {
                "tool": "pubmed_client",
                "action": "fetch",
                "result": {"articles": [asdict(a) for a in arts], "missing_pmids": []},
            },
        )
        found = {a.pmid for a in arts}
        missing = [p for p in pmids if p not in found]
        if missing:
            searches[-1]["note"] = f"PubMed 查無並已移除：{missing}"
        pmids = [p for p in pmids if p in found]

    ncts: list[str] = []
    ct = ss.get("ctgov") or {}
    if ct.get("cond") or ct.get("intr"):
        r = ctgov.search(
            cond=ct.get("cond"), intr=ct.get("intr"), status=ct.get("status"), page_size=retmax
        )
        session.add_sources(state, {"tool": "ctgov_client", "action": "search", "result": r})
        ncts = [s["nct_id"] for s in r["studies"]]
        searches.append(
            {
                "source": "ctgov",
                "query": json.dumps(r["query"], ensure_ascii=False),
                "count": r["total_count"],
                "retrieved": len(ncts),
                "run_at": _now(),
            }
        )
    # 摘要中登錄的 NCT：抓完整紀錄
    for p in pmids:
        for nct in state["sources"]["pubmed"][p].get("registry_ids", []):
            if not nct.upper().startswith("NCT") or nct in state["sources"]["ctgov"]:
                continue
            try:
                rec = ctgov.get(nct)
            except (NotFound, ValueError) as e:
                log(TOOL, f"略過 {nct}：{e}")
                continue
            session.add_sources(state, {"tool": "ctgov_client", "action": "get", "result": rec})
            ncts.append(rec["nct_id"])
    return pmids, list(dict.fromkeys(ncts)), searches


# ---------------------------------------------------------------- acquire：map + reduce


def _priority(article: dict) -> int:
    pts = {t.lower() for t in article.get("publication_types", [])}
    if pts & {"systematic review", "meta-analysis"}:
        return 0
    if "randomized controlled trial" in pts:
        return 1
    return 2


def link_records(state: dict, pmids: list[str], ncts: list[str]) -> dict[str, list[str]]:
    """文章 ↔ 試驗：摘要 registry_ids 或試驗 references 任一方向對上即視為同一研究。"""
    links: dict[str, list[str]] = {p: [] for p in pmids}
    for p in pmids:
        reg = {r.upper() for r in state["sources"]["pubmed"][p].get("registry_ids", [])}
        for n in ncts:
            refs = {  # BACKGROUND 引用只是「引用」，不代表同一研究
                str(r.get("pmid"))
                for r in state["sources"]["ctgov"][n].get("references", [])
                if r.get("type") in PUBLISHED_REF_TYPES
            }
            if n in reg or p in refs:
                links[p].append(n)
    return links


def run_acquire(
    state: dict,
    llm: Completer,
    pubmed: PubMedClient,
    ctgov: CTGovClient,
    retmax: int = 50,
    max_screen: int = 30,
) -> dict:
    session.require(state, "ask")
    pmids, ncts, searches = retrieve(state, pubmed, ctgov, retmax)
    links = link_records(state, pmids, ncts)
    linked_ncts = {n for ns in links.values() for n in ns}

    queue: list[tuple[str, str, dict]] = [
        ("article", p, state["sources"]["pubmed"][p])
        for p in sorted(pmids, key=lambda p: _priority(state["sources"]["pubmed"][p]))
    ] + [("trial", n, state["sources"]["ctgov"][n]) for n in ncts if n not in linked_ncts]

    system = system_prompt()
    candidates: list[dict] = []
    for i, (kind, ref, rec) in enumerate(queue):
        if i < max_screen:
            try:
                card = _llm_json(llm, system, screen_prompt(state, kind, rec), check_card)
            except GuardrailError as e:  # 單篇失敗不拖垮整批，交醫師在中斷點判斷
                card = {"decision": "uncertain", "note": f"自動初篩失敗：{e}"}
        else:
            card = {"decision": "uncertain", "note": f"超過逐篇初篩上限 {max_screen}，未經初篩"}
        # ID 一律由 runner 依原始資料填入，丟棄模型可能自帶的任何 ID 欄位
        card = {k: v for k, v in card.items() if k not in ("pmid", "nct_id", "linked")}
        if kind == "article":
            card = {"pmid": ref, "found_by": ["pubmed"], **card}
            if links[ref]:
                card["linked"] = links[ref]
                card["found_by"].append("ctgov")
        else:
            card = {"nct_id": ref, "found_by": ["ctgov"], **card}
        candidates.append(card)

    _mark_secondary(state, candidates)

    unpublished = [
        n
        for n in ncts
        if n not in linked_ncts
        and state["sources"]["ctgov"][n].get("overall_status") == "COMPLETED"
        and state["sources"]["ctgov"][n].get("has_results")
        and not any(
            r.get("type") in PUBLISHED_REF_TYPES
            for r in state["sources"]["ctgov"][n].get("references", [])
        )
    ]
    decisions = [c["decision"] for c in candidates]
    out = {
        "searches": searches,
        "candidates": candidates,
        "unpublished_with_results": unpublished,
        "prisma_counts": {
            "identified": len(pmids) + len(ncts),
            "duplicates_removed": len(linked_ncts),
            "screened": len(candidates),
            "excluded": decisions.count("exclude"),
            "included": decisions.count("include"),
        },
        "runner": {"max_screen": max_screen, "screened_by_llm": min(len(queue), max_screen)},
    }
    session.set_step(state, "acquire", out)
    return out


def _mark_secondary(state: dict, candidates: list[dict]) -> None:
    """同一 NCT 對到多篇文章：最早發表者為主文，其餘標 secondary_publication_of（待醫師確認）。"""
    by_nct: dict[str, list[dict]] = {}
    for c in candidates:
        for n in c.get("linked", []):
            by_nct.setdefault(n, []).append(c)
    for group in by_nct.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda c: state["sources"]["pubmed"][c["pmid"]].get("year") or "9999")
        for c in group[1:]:
            c.setdefault("secondary_publication_of", group[0]["pmid"])


# ---------------------------------------------------------------- CLI


def main(
    argv: list[str] | None = None,
    llm: Completer | None = None,
    pubmed: PubMedClient | None = None,
    ctgov: CTGovClient | None = None,
) -> int:
    ap = argparse.ArgumentParser(prog=TOOL, description="EBM 5A 自動 runner（遇中斷點即停）")
    ap.add_argument("--state", type=Path, default=session.DEFAULT_STATE)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask")
    a.add_argument("--force", action="store_true", help="覆寫已確認的 ask")
    q = sub.add_parser("acquire")
    q.add_argument("--retmax", type=int, default=50)
    q.add_argument("--max-screen", type=int, default=30)
    args = ap.parse_args(argv)
    try:
        state = session.load(args.state)
        llm = llm or completer_from_env()
        pubmed = pubmed or PubMedClient()
        if args.cmd == "ask":
            out = run_ask(state, llm, pubmed, args.force)
            summary = {
                "question_type": out["question_type"],
                "pubmed": out["search_strategy"]["pubmed"],
                "pubmed_count": out["search_strategy"].get("pubmed_count"),
                "open_questions": out.get("open_questions", []),
            }
        else:
            out = run_acquire(
                state, llm, pubmed, ctgov or CTGovClient(), args.retmax, args.max_screen
            )
            summary = {"prisma_counts": out["prisma_counts"], "searches": out["searches"]}
        session.save(state, args.state)
        emit({"tool": TOOL, "action": args.cmd, "status": "pending_review", "result": summary})
        log(TOOL, f"🛑 中斷點：請醫師檢視後執行 session.py approve {args.cmd} --by '<醫師>'")
        return EXIT_OK
    except (ValueError, OSError) as e:
        log(TOOL, str(e))
        return EXIT_USAGE
    except ExternalServiceError as e:
        log(TOOL, str(e))
        return EXIT_EXTERNAL
    except GuardrailError as e:
        log(TOOL, f"護欄攔截：{e}")
        return EXIT_GUARDRAIL


if __name__ == "__main__":
    sys.exit(main())
