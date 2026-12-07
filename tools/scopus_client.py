#!/usr/bin/env python3
"""Scopus Search API client —— 僅作檢索輔助（discovery only）。

為什麼只當檢索輔助（使用者 2026-12-07 決定）：
Elsevier API Service Agreement §2.4 限制 Scopus 資料接入 AI 系統（含 RAG、快取層），
且 Scopus 摘要不得公開顯示。本 Agent 會把內容送往外部 LLM、日後可能嵌入 EMR，因此：

1. 只請求書目欄位（`field=`），**不取摘要**；萬一回應帶了 dc:description 也丟棄。
2. Scopus 結果不能直接成為可引用來源。要引用必須回到 PubMed：
   有 pubmed-id 直接用；只有 DOI 時以 PubMed `"<doi>"[doi]` 反查；兩者皆無 → unresolved。
3. 輸出的 `result.pmids` 可直接 pipe 給 `pubmed_client.py fetch`，由 PubMed 摘要作為依據。
4. Scopus 結果不寫入 memory/knowledge_base.md（長期保存受協議限制）。

CLI：
    scopus_client.py search --query 'TITLE-ABS-KEY(empagliflozin AND "heart failure")' \
        --count 50 --resolve-pmid \
      | pubmed_client.py fetch | session.py add-sources

環境變數：SCOPUS_API_KEY（必填）、SCOPUS_INSTTOKEN（選填，機構授權 token）。
限制：Scopus Search 9 req/s、每週 20,000 次；STANDARD view 每頁最多 200 筆。
exit code：0 成功、1 使用錯誤（含未設定金鑰）、2 外部服務失敗、3 檢索 0 筆。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools._common import (
    EXIT_EXTERNAL,
    EXIT_GUARDRAIL,
    EXIT_OK,
    EXIT_USAGE,
    ExternalServiceError,
    GuardrailError,
    RateLimiter,
    emit,
    http_get,
    load_dotenv,
    log,
)

TOOL = "scopus_client"
API = "https://api.elsevier.com/content/search/scopus"
MAX_COUNT = 200  # STANDARD view 每頁上限
FIELDS = (
    "dc:identifier",
    "eid",
    "dc:title",
    "dc:creator",
    "prism:publicationName",
    "prism:coverDate",
    "prism:doi",
    "pubmed-id",
    "citedby-count",
    "subtypeDescription",
)
SOURCE_NOTE = (
    "Scopus（Elsevier）僅作檢索輔助：未取摘要；可引用的依據一律為 PubMed 摘要（result.pmids）。"
)
HTTP_HINTS = {
    "401": "Scopus API key 無效或未提供（HTTP 401）",
    "403": "此 API key 無 Scopus 授權，或需在機構網路／提供 SCOPUS_INSTTOKEN（HTTP 403）",
    "429": "Scopus 已超過速率或每週配額（HTTP 429），請稍後再試",
}

ScopusGet = Callable[..., bytes]
_UNSET: str | None = "\0unset"  # 哨兵：區分「未傳入（讀環境變數）」與「明確傳 None」


class PubMedSearcher(Protocol):
    def search(self, term: str, retmax: int = 20) -> dict: ...


def _parse_entry(e: dict) -> dict:
    sid = (e.get("dc:identifier") or "").removeprefix("SCOPUS_ID:") or None
    try:
        cited = int(e.get("citedby-count", ""))
    except ValueError:
        cited = None
    return {
        "scopus_id": sid,
        "eid": e.get("eid"),
        "doi": e.get("prism:doi"),
        "pmid": e.get("pubmed-id"),
        "title": e.get("dc:title"),
        "first_author": e.get("dc:creator"),
        "journal": e.get("prism:publicationName"),
        "cover_date": e.get("prism:coverDate"),
        "doc_type": e.get("subtypeDescription"),
        "cited_by": cited,
    }  # 刻意白名單：dc:description（摘要）等其他欄位一律不保留


class ScopusClient:
    def __init__(
        self,
        api_key: str | None = _UNSET,
        insttoken: str | None = _UNSET,
        getter: ScopusGet = http_get,
        limiter: RateLimiter | None = None,
    ) -> None:
        if api_key is _UNSET or insttoken is _UNSET:
            load_dotenv()
        self.api_key = os.environ.get("SCOPUS_API_KEY") or None if api_key is _UNSET else api_key
        self.insttoken = (
            os.environ.get("SCOPUS_INSTTOKEN") or None if insttoken is _UNSET else insttoken
        )
        self._get = getter
        self._limiter = limiter or RateLimiter(8)  # 官方 9 req/s，留餘裕

    def search(
        self,
        query: str,
        count: int = 25,
        start: int = 0,
        date: str | None = None,
        sort: str = "relevancy",
    ) -> dict:
        if not self.api_key:
            raise ValueError("未設定 SCOPUS_API_KEY（見 .env.example）")
        if not query.strip():
            raise ValueError("檢索式不可為空")
        params = {
            "query": query,
            "count": str(max(1, min(count, MAX_COUNT))),
            "start": str(start),
            "field": ",".join(FIELDS),
            "sort": sort,
        }
        if date:
            params["date"] = date
        headers = {"X-ELS-APIKey": self.api_key, "Accept": "application/json"}
        if self.insttoken:
            headers["X-ELS-Insttoken"] = self.insttoken
        self._limiter.wait()
        try:
            raw = self._get(API, params, headers)
        except ExternalServiceError as e:
            m = re.search(r"HTTP (\d{3})", str(e))
            if m and m.group(1) in HTTP_HINTS:
                raise ExternalServiceError(HTTP_HINTS[m.group(1)]) from e
            raise
        try:
            sr = json.loads(raw)["search-results"]
        except (json.JSONDecodeError, KeyError) as e:
            raise ExternalServiceError(f"Scopus 回應格式錯誤：{e}") from e
        entries = [e for e in sr.get("entry", []) if "error" not in e]
        return {
            "query": query,
            "total": int(sr.get("opensearch:totalResults", 0) or 0),
            "records": [_parse_entry(e) for e in entries],
        }


def resolve_pmids(result: dict, pubmed: PubMedSearcher) -> dict:
    """把 Scopus 紀錄對回 PubMed PMID；回傳新 dict（含 pmids、unresolved）。"""
    records, pmids, unresolved = [], [], []
    for r in result["records"]:
        r = dict(r)
        if r.get("pmid"):
            r["pmid_source"] = "scopus"
        elif r.get("doi"):
            hit = pubmed.search(f'"{r["doi"]}"[doi]', retmax=2)
            if len(hit.get("pmids", [])) == 1:
                r["pmid"], r["pmid_source"] = hit["pmids"][0], "pubmed_doi_lookup"
        if r.get("pmid"):
            if r["pmid"] not in pmids:
                pmids.append(r["pmid"])
        else:
            r["pmid_source"] = None
            unresolved.append(r)
        records.append(r)
    return {**result, "records": records, "pmids": pmids, "unresolved": unresolved}


def main(
    argv: list[str] | None = None,
    client: ScopusClient | None = None,
    pubmed: PubMedSearcher | None = None,
) -> int:
    ap = argparse.ArgumentParser(prog=TOOL, description="Scopus Search API client（檢索輔助）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("--query", required=True, help="Scopus 語法，例：TITLE-ABS-KEY(...)")
    s.add_argument("--count", type=int, default=25)
    s.add_argument("--start", type=int, default=0)
    s.add_argument("--date", help="年份範圍，例：2015-2026")
    s.add_argument("--sort", default="relevancy")
    s.add_argument("--resolve-pmid", action="store_true", help="以 PubMed 反查缺 PMID 的 DOI")
    args = ap.parse_args(argv)

    client = client or ScopusClient()
    try:
        res = client.search(args.query, args.count, args.start, args.date, args.sort)
        if args.resolve_pmid:
            if pubmed is None:
                from tools.pubmed_client import PubMedClient

                pubmed = PubMedClient()
            res = resolve_pmids(res, pubmed)
        else:
            res["pmids"] = list(dict.fromkeys(r["pmid"] for r in res["records"] if r["pmid"]))
            res["unresolved"] = [r for r in res["records"] if not r["pmid"]]
        res["source_note"] = SOURCE_NOTE
        log(
            TOOL,
            f"total={res['total']} returned={len(res['records'])} "
            f"pmids={len(res['pmids'])} unresolved={len(res['unresolved'])}",
        )
        emit({"tool": TOOL, "action": "search", "result": res})
        if not res["records"]:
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
