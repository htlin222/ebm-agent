#!/usr/bin/env python3
"""ClinicalTrials.gov API v2 client：查 NCT 編號、試驗設計、主要結果與關聯 PMID。

用途：
1. 驗證 NCT 編號真實存在（防幻覺）。
2. 比對文獻與登錄內容（primary outcome 是否被更換 → outcome switching）。
3. 找尚未發表但已有結果的試驗（publication bias 的補強）。

CLI：
    ctgov_client.py get --nct NCT01131676
    ctgov_client.py search --cond "type 2 diabetes" --intr empagliflozin \
                           --status COMPLETED --page-size 20

exit code：0 成功、1 使用錯誤、2 外部服務失敗、3 查無資料（NCT 不存在／search 0 筆）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools._common import (
    EXIT_EXTERNAL,
    EXIT_GUARDRAIL,
    EXIT_OK,
    EXIT_USAGE,
    ExternalServiceError,
    GuardrailError,
    HttpGet,
    RateLimiter,
    emit,
    http_get,
    log,
)

API = "https://clinicaltrials.gov/api/v2"
TOOL = "ctgov_client"
NCT_RE = re.compile(r"^NCT\d{8}$")


class NotFound(GuardrailError):
    pass


def _get(getter: HttpGet, url: str, params: dict[str, str]) -> dict:
    try:
        raw = getter(url, params)
    except ExternalServiceError as e:
        if "HTTP 404" in str(e):
            raise NotFound(str(e)) from e
        raise
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise ExternalServiceError(f"ClinicalTrials.gov 回應不是 JSON：{e}") from e


def summarize(study: dict) -> dict:
    """把 API v2 的巢狀結構壓成評讀需要的欄位。數值保留原字串，不做轉換。"""
    ps = study.get("protocolSection", {})
    ident = ps.get("identificationModule", {})
    status = ps.get("statusModule", {})
    design = ps.get("designModule", {})
    arms = ps.get("armsInterventionsModule", {})
    outcomes = ps.get("outcomesModule", {})
    sponsor = ps.get("sponsorCollaboratorsModule", {})
    refs = ps.get("referencesModule", {}).get("references", [])
    enroll = design.get("enrollmentInfo", {})

    out = {
        "nct_id": ident.get("nctId"),
        "brief_title": ident.get("briefTitle"),
        "official_title": ident.get("officialTitle"),
        "acronym": ident.get("acronym"),
        "overall_status": status.get("overallStatus"),
        "start_date": status.get("startDateStruct", {}).get("date"),
        "completion_date": status.get("completionDateStruct", {}).get("date"),
        "study_type": design.get("studyType"),
        "phases": design.get("phases", []),
        "allocation": design.get("designInfo", {}).get("allocation"),
        "masking": design.get("designInfo", {}).get("maskingInfo", {}).get("masking"),
        "enrollment": {"count": enroll.get("count"), "type": enroll.get("type")},
        "conditions": ps.get("conditionsModule", {}).get("conditions", []),
        "interventions": [
            {"type": i.get("type"), "name": i.get("name")} for i in arms.get("interventions", [])
        ],
        "primary_outcomes": [
            {"measure": o.get("measure"), "time_frame": o.get("timeFrame")}
            for o in outcomes.get("primaryOutcomes", [])
        ],
        "secondary_outcome_count": len(outcomes.get("secondaryOutcomes", [])),
        "lead_sponsor": sponsor.get("leadSponsor", {}).get("name"),
        "references": [
            {"pmid": r.get("pmid"), "type": r.get("type"), "citation": r.get("citation")}
            for r in refs
        ],
        "has_results": bool(study.get("hasResults")),
        "results": None,
    }
    rs = study.get("resultsSection")
    if rs:
        out["results"] = _summarize_results(rs)
    return out


def _summarize_results(rs: dict) -> dict:
    measures = []
    for om in rs.get("outcomeMeasuresModule", {}).get("outcomeMeasures", []):
        groups = {g["id"]: g.get("title") for g in om.get("groups", [])}
        values = []
        for cls in om.get("classes", []):
            for cat in cls.get("categories", []):
                for m in cat.get("measurements", []):
                    values.append(
                        {
                            "group": groups.get(m.get("groupId"), m.get("groupId")),
                            "class": cls.get("title"),
                            "category": cat.get("title"),
                            "value": m.get("value"),
                            "lower": m.get("lowerLimit"),
                            "upper": m.get("upperLimit"),
                            "spread": m.get("spread"),
                        }
                    )
        analyses = [
            {
                "groups": [groups.get(g, g) for g in a.get("groupIds", [])],
                "param_type": a.get("paramType"),
                "param_value": a.get("paramValue"),
                "ci_pct": a.get("ciPctValue"),
                "ci_lower": a.get("ciLowerLimit"),
                "ci_upper": a.get("ciUpperLimit"),
                "p_value": a.get("pValue"),
                "method": a.get("statisticalMethod"),
                "non_inferiority": a.get("testedNonInferiority"),
            }
            for a in om.get("analyses", [])
        ]
        measures.append(
            {
                "type": om.get("type"),
                "title": om.get("title"),
                "time_frame": om.get("timeFrame"),
                "unit": om.get("unitOfMeasure"),
                "param_type": om.get("paramType"),
                "values": values,
                "analyses": analyses,
            }
        )
    return {"outcome_measures": measures}


class CTGovClient:
    def __init__(self, getter: HttpGet = http_get, limiter: RateLimiter | None = None) -> None:
        self._get = getter
        # 官方未公告硬性上限；保守設 3 req/s
        self._limiter = limiter or RateLimiter(3)

    def get(self, nct_id: str) -> dict:
        nct_id = nct_id.strip().upper()
        if not NCT_RE.match(nct_id):
            raise ValueError(f"NCT 編號格式錯誤：{nct_id}（應為 NCT + 8 位數字）")
        self._limiter.wait()
        try:
            return summarize(_get(self._get, f"{API}/studies/{nct_id}", {}))
        except NotFound as e:
            raise NotFound(f"ClinicalTrials.gov 查無 {nct_id}") from e

    def search(
        self,
        cond: str | None = None,
        intr: str | None = None,
        term: str | None = None,
        status: list[str] | None = None,
        page_size: int = 20,
    ) -> dict:
        if not any((cond, intr, term)):
            raise ValueError("search 至少需要 --cond、--intr、--term 其中之一")
        params = {"pageSize": str(page_size), "countTotal": "true", "format": "json"}
        if cond:
            params["query.cond"] = cond
        if intr:
            params["query.intr"] = intr
        if term:
            params["query.term"] = term
        if status:
            params["filter.overallStatus"] = ",".join(status)
        self._limiter.wait()
        data = _get(self._get, f"{API}/studies", params)
        studies = [summarize(s) for s in data.get("studies", [])]
        for s in studies:  # 搜尋清單不需完整結果，避免輸出過大
            s["results"] = None
        return {
            "query": {k: v for k, v in params.items() if k.startswith(("query.", "filter."))},
            "total_count": data.get("totalCount", len(studies)),
            "studies": studies,
            "next_page_token": data.get("nextPageToken"),
        }


def main(argv: list[str] | None = None, client: CTGovClient | None = None) -> int:
    ap = argparse.ArgumentParser(prog=TOOL, description="ClinicalTrials.gov API v2 client")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get")
    g.add_argument("--nct", required=True)
    s = sub.add_parser("search")
    s.add_argument("--cond")
    s.add_argument("--intr")
    s.add_argument("--term")
    s.add_argument("--status", action="append", help="可重複，例：COMPLETED")
    s.add_argument("--page-size", type=int, default=20)
    args = ap.parse_args(argv)

    client = client or CTGovClient()
    try:
        if args.cmd == "get":
            emit({"tool": TOOL, "action": "get", "result": client.get(args.nct)})
            return EXIT_OK
        res = client.search(args.cond, args.intr, args.term, args.status, args.page_size)
        log(TOOL, f"total={res['total_count']} returned={len(res['studies'])}")
        emit({"tool": TOOL, "action": "search", "result": res})
        if not res["studies"]:
            raise GuardrailError("檢索結果 0 筆")
        return EXIT_OK
    except ValueError as e:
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
