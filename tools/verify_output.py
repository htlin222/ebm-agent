#!/usr/bin/env python3
"""防幻覺硬護欄：比對 Agent 的最終 Markdown 輸出與 session_state.json 中的原始資料。

這是程式碼護欄，不是 prompt。任一檢查失敗 → exit 3，流程中止。

檢查項目：
  C1 引用存在：每個 PMID / NCT 都必須登記在 sources（由工具抓回），否則視為捏造。
  C2 引用已納入：若 acquire 已 approved，引用必須在醫師確認的納入清單內。
  C3 數字可追溯：每段（空行分隔；表格逐列）中的數字，必須能在下列之一找到：
       - 該段所引用來源的原文（PubMed 摘要／標題、ClinicalTrials.gov 紀錄）
       - stats_calc 結果（允許四捨五入顯示，含比例 ↔ 百分比換算）
       - 臨床問題本身（去識別化後的文字）
     未引用任何來源的段落，只能使用 stats 與問題本身的數字。
  C4 abstract only 標註：引用了僅有摘要的來源時，輸出必須出現 "abstract only"。
  C5 免責聲明：必須包含 SOUL.md §6 固定免責聲明。
  C6 無直接醫囑：不得出現「請給予／請開立 … mg」等句型。
  C7 無殘留 PHI：輸出再過一次 phi_scrubber，不得偵測到識別子。
  C8 NLM 來源標示：引用任何 PMID 時，必須包含 SOUL.md §7 資料來源聲明
     （NLM 資料條款要求 "Courtesy of the U.S. National Library of Medicine"）。
  C9 病人版白話（僅 --audience patient）：不得出現文獻編號（PMID / NCT）與專業統計術語
     （hazard ratio、HR、CI、GRADE、NNT、p 值…）；引用與統計細節放醫師版。
     病人版不引用來源，因此依 C3 規則，數字只能來自 stats_calc 結果或臨床問題本身。

豁免（刻意保守，皆列於 report.exempt_rules 供審計）：
  西元年份（1900–2100）、"95%"（信賴區間標示）、「每 100 / 1000 人」的分母、
  行首清單序號與標題序號、GRADE/ROB 等工具名稱中的數字（例：ROB 2、QUADAS-2）。

已知限制：小整數（如 1、2、3）容易在來源中「碰巧」出現，C3 對它們的保護力較弱。

CLI：
    verify_output.py report.md [--state memory/session_state.json] [--audience clinician|patient]
    cat report.md | verify_output.py -
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import phi_scrubber
from tools._common import EXIT_GUARDRAIL, EXIT_OK, EXIT_USAGE, emit, log
from tools.session import DEFAULT_STATE, load

TOOL = "verify_output"
DISCLAIMER = "本內容為實證文獻整理之決策輔助資訊，不構成醫療建議或醫囑。"
NLM_ATTRIBUTION = "Courtesy of the U.S. National Library of Medicine"
AUDIENCES = ("clinician", "patient")
PATIENT_JARGON_RE = re.compile(
    r"hazard ratio|odds ratio|relative risk|confidence interval|信賴區間|統計顯著|"
    r"(?<![A-Za-z])(?:HR|OR|RR|ARR|RRR|NNT|NNH|CI|GRADE)(?![A-Za-z])|"
    r"\bp\s*[<>=≤≥]|p\s*值",
    re.I,
)

PMID_RE = re.compile(r"PMID\s*[:：]?\s*(\d{1,9})", re.I)
NCT_RE = re.compile(r"\bNCT\d{8}\b", re.I)
NUM_RE = re.compile(r"(?<![\w.])[-−]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\w.])[-−]?\d+(?:\.\d+)?")
ORDER_RE = re.compile(
    r"(請|應|須|需)(給予|開立|使用|服用)[^。\n]{0,30}?\d+(\.\d+)?\s*(mg|mcg|μg|g|mL|IU|單位)"
)

EXEMPT_PATTERNS = [
    ("citation", re.compile(r"PMID\s*[:：]?\s*\d+|NCT\d{8}|doi:\S+|10\.\d{4,9}/\S+", re.I)),
    ("ci_label", re.compile(r"95\s*%\s*(CI|信賴區間|confidence)", re.I)),
    ("per_n", re.compile(r"(每|per)\s*(100|1,?000)\s*(人|位|名|people|patients)?", re.I)),
    (
        "tool_names",
        re.compile(
            r"ROB\s*-?\s*2|ROBINS-[IE]|QUADAS-2|AMSTAR\s*-?\s*2|PRISMA\s*20\d\d|"
            r"QUIPS|GRADE|5A|PICO|T2DM|COVID-19|SGLT2i?|GLP-1(\s*RA)?|DPP-4i?|"
            r"HbA1c|NYHA\s*[IV]+|CKD\s*(stage\s*)?\d|eGFR|LDL-C",
            re.I,
        ),
    ),
    ("list_marker", re.compile(r"^\s*(#{1,6}\s*)?(\d+[.)、]|[-*]\s+\d+[.)])\s", re.M)),
    ("heading_num", re.compile(r"^\s*#{1,6}\s*\d+(\.\d+)*", re.M)),
    ("section_ref", re.compile(r"§\s*\d+")),
]


# ---------------------------------------------------------------- 數字處理


def _parse(tok: str) -> tuple[Decimal, int] | None:
    t = tok.replace(",", "").replace("−", "-")
    try:
        d = Decimal(t)
    except Exception:
        return None
    decimals = len(t.split(".")[1]) if "." in t else 0
    return d, decimals


def _numbers_in(text: str) -> list[Decimal]:
    out = []
    for m in NUM_RE.finditer(text):
        p = _parse(m.group(0))
        if p:
            out.append(p[0])
    return out


def _numbers_in_obj(obj: object) -> list[Decimal]:
    """遞迴收集 JSON 結構中的所有數字（含字串中的數字）。"""
    out: list[Decimal] = []
    if isinstance(obj, bool) or obj is None:
        return out
    if isinstance(obj, (int, float)):
        out.append(Decimal(repr(obj)))
    elif isinstance(obj, str):
        out.extend(_numbers_in(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_numbers_in_obj(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_numbers_in_obj(v))
    return out


def _round(v: Decimal, decimals: int) -> Decimal:
    return v.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def number_supported(value: Decimal, decimals: int, pool: list[Decimal]) -> bool:
    target = abs(value)
    for v in pool:
        v = abs(v)
        for cand in (v, v * 100, v / 100):
            try:
                if _round(cand, decimals) == target:
                    return True
            except Exception:
                continue
    return False


def _is_year(d: Decimal, decimals: int) -> bool:
    return decimals == 0 and 1900 <= d <= 2100


# ---------------------------------------------------------------- 主邏輯


def _units(markdown: str) -> list[tuple[int, str]]:
    """切成檢查單位：空行分隔的段落；表格每列各自一單位。回傳 (起始行號, 文字)。"""
    units: list[tuple[int, str]] = []
    buf: list[str] = []
    start = 1
    for i, line in enumerate(markdown.splitlines(), 1):
        if line.lstrip().startswith("|"):
            if buf:
                units.append((start, "\n".join(buf)))
                buf = []
            if not re.match(r"^\s*\|[\s:|-]+\|\s*$", line):  # 略過分隔列
                units.append((i, line))
            continue
        if not line.strip():
            if buf:
                units.append((start, "\n".join(buf)))
                buf = []
            continue
        if not buf:
            start = i
        buf.append(line)
    if buf:
        units.append((start, "\n".join(buf)))
    return units


def _source_text(state: dict, ref: str) -> list[Decimal]:
    src = state["sources"]
    if ref.upper().startswith("NCT"):
        return _numbers_in_obj(src["ctgov"].get(ref.upper(), {}))
    a = src["pubmed"].get(ref)
    if not a:
        return []
    return _numbers_in(a.get("title", "")) + _numbers_in(a.get("abstract", ""))


def verify(markdown: str, state: dict, audience: str = "clinician") -> dict:
    violations: list[dict] = []
    src = state["sources"]

    def v(check: str, detail: str, line: int | None = None) -> None:
        violations.append({"check": check, "line": line, "detail": detail})

    # C1 / C2 引用
    cited_pmids = PMID_RE.findall(markdown)
    cited_ncts = [n.upper() for n in NCT_RE.findall(markdown)]
    for p in sorted(set(cited_pmids)):
        if p not in src["pubmed"]:
            v("C1_citation_exists", f"PMID {p} 不在本 session 抓回的資料中（疑似捏造）")
    for n in sorted(set(cited_ncts)):
        if n not in src["ctgov"]:
            v("C1_citation_exists", f"{n} 不在本 session 抓回的資料中（疑似捏造）")
    acq = state["steps"].get("acquire", {})
    if acq.get("status") == "approved":
        included = {str(x).upper() for x in acq.get("included", [])}
        for ref in set(cited_pmids) | set(cited_ncts):
            if ref.upper() not in included:
                v("C2_citation_included", f"{ref} 未在醫師確認的納入清單中")

    # C3 數字
    global_pool: list[Decimal] = _numbers_in(state["question"]["text"])
    for s in src["stats"]:
        global_pool.extend(_numbers_in_obj(s["result"]))
    checked = 0
    for line_no, unit in _units(markdown):
        refs = PMID_RE.findall(unit) + [n.upper() for n in NCT_RE.findall(unit)]
        pool = list(global_pool)
        for r in refs:
            pool.extend(_source_text(state, r))
        masked = unit
        for _, pat in EXEMPT_PATTERNS:
            masked = pat.sub(lambda m: " " * len(m.group(0)), masked)
        for m in NUM_RE.finditer(masked):
            parsed = _parse(m.group(0))
            if not parsed:
                continue
            d, dec = parsed
            if _is_year(d, dec):
                continue
            checked += 1
            if not number_supported(d, dec, pool):
                where = f"（本段引用：{', '.join(refs)}）" if refs else "（本段未引用來源）"
                v(
                    "C3_number_traceable",
                    f"數字 {m.group(0)} 無法追溯{where}：{unit.strip()[:80]}",
                    line_no,
                )

    # C4 abstract only
    abstract_only = [
        p for p in set(cited_pmids) if src["pubmed"].get(p, {}).get("text_scope") == "abstract_only"
    ]
    if abstract_only and "abstract only" not in markdown.lower():
        v(
            "C4_abstract_only_flag",
            f"引用了僅有摘要的來源 {sorted(abstract_only)}，但未標註 (abstract only)",
        )

    # C5 免責聲明
    if DISCLAIMER not in markdown:
        v("C5_disclaimer", "缺少 SOUL.md §6 固定免責聲明")

    # C9 病人版白話
    if audience not in AUDIENCES:
        raise ValueError(f"audience 必須為 {AUDIENCES}，收到 {audience}")
    if audience == "patient":
        if cited_pmids or cited_ncts:
            v("C9_patient_plain_language", "病人版不放文獻編號（PMID / NCT），引用請見醫師版")
        for m in PATIENT_JARGON_RE.finditer(markdown):
            line = markdown[: m.start()].count("\n") + 1
            v("C9_patient_plain_language", f"病人版出現專業術語「{m.group(0)}」", line)

    # C8 NLM 來源標示
    if cited_pmids and NLM_ATTRIBUTION not in markdown:
        v("C8_nlm_attribution", "引用了 PubMed 文獻，但缺少 SOUL.md §7 資料來源聲明")

    # C6 直接醫囑
    for m in ORDER_RE.finditer(markdown):
        line = markdown[: m.start()].count("\n") + 1
        v("C6_no_direct_order", f"疑似直接醫囑：「{m.group(0)}」", line)

    # C7 殘留 PHI
    scrubbed = phi_scrubber.scrub(markdown)
    leaked = {k: n for k, n in scrubbed.counts.items() if k != "DATE"}
    if leaked or phi_scrubber.has_residual_risk(scrubbed):
        v("C7_no_phi", f"輸出中偵測到疑似識別子：{leaked or '未標籤姓名'}")

    return {
        "tool": TOOL,
        "ok": not violations,
        "violations": violations,
        "summary": {
            "pmids_cited": sorted(set(cited_pmids)),
            "ncts_cited": sorted(set(cited_ncts)),
            "numbers_checked": checked,
        },
        "exempt_rules": [name for name, _ in EXEMPT_PATTERNS] + ["year_1900_2100"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog=TOOL, description="防幻覺輸出驗證")
    ap.add_argument("report", help="Markdown 檔路徑，或 - 代表 stdin")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument("--audience", choices=AUDIENCES, default="clinician")
    args = ap.parse_args(argv)
    try:
        md = (
            sys.stdin.read()
            if args.report == "-"
            else Path(args.report).read_text(encoding="utf-8")
        )
        state = load(args.state)
    except (OSError, ValueError, json.JSONDecodeError) as e:
        log(TOOL, str(e))
        return EXIT_USAGE
    report = verify(md, state, args.audience)
    emit(report)
    if not report["ok"]:
        log(TOOL, f"護欄攔截：{len(report['violations'])} 項違規，流程中止")
        return EXIT_GUARDRAIL
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
