#!/usr/bin/env python3
"""PubMed E-utilities client：檢索 PMID、抓摘要與書目資料。

MVP 只抓 abstract（每筆輸出 `"text_scope": "abstract_only"`）；全文介面 `fetch_fulltext`
已預留，第二階段接 PMC OA XML。

CLI（可 pipe 串接）：
    pubmed_client.py search --term '"heart failure"[tiab] AND sglt2' --retmax 20
    pubmed_client.py fetch --pmids 26378978,12345678
    pubmed_client.py search --term '...' | pubmed_client.py fetch      # 從 stdin 讀 pmids

環境變數：NCBI_API_KEY（選填，提高 rate limit 至 10 req/s）、NCBI_EMAIL（選填，NCBI 建議提供）。
exit code：0 成功、1 使用錯誤、2 外部服務失敗、3 查無資料（search 0 筆／fetch 有 PMID 不存在）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

if __package__ in (None, ""):  # 允許 `python tools/pubmed_client.py` 直接執行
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
    load_dotenv,
    log,
    read_stdin_json,
)

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
TOOL = "pubmed_client"
MAX_FETCH_BATCH = 200  # NCBI 建議單次 efetch ≤ 200 筆


@dataclass
class Article:
    pmid: str
    title: str
    abstract: str
    journal: str
    year: str | None
    authors: list[str]
    publication_types: list[str]
    doi: str | None = None
    mesh_terms: list[str] = field(default_factory=list)
    registry_ids: list[str] = field(default_factory=list)  # 例：NCT 編號（DataBankList）
    text_scope: str = "abstract_only"


class FullTextNotAvailable(NotImplementedError):
    """全文介面預留（第二階段：PMC OA XML）。"""


class PubMedClient:
    def __init__(
        self,
        api_key: str | None = None,
        email: str | None = None,
        getter: HttpGet = http_get,
        limiter: RateLimiter | None = None,
    ) -> None:
        load_dotenv()
        self.api_key = api_key if api_key is not None else os.environ.get("NCBI_API_KEY") or None
        self.email = email if email is not None else os.environ.get("NCBI_EMAIL") or None
        self._get = getter
        self._limiter = limiter or RateLimiter(10 if self.api_key else 3)

    def _params(self, **extra: str) -> dict[str, str]:
        p = {"tool": "ebm-agent", **extra}
        if self.api_key:
            p["api_key"] = self.api_key
        if self.email:
            p["email"] = self.email
        return p

    def _call(self, endpoint: str, **params: str) -> bytes:
        self._limiter.wait()
        return self._get(f"{EUTILS}/{endpoint}", self._params(**params))

    # ------------------------------------------------------------ search

    def search(
        self,
        term: str,
        retmax: int = 20,
        mindate: str | None = None,
        maxdate: str | None = None,
        sort: str = "relevance",
    ) -> dict:
        if not term.strip():
            raise ValueError("檢索式不可為空")
        params = {
            "db": "pubmed",
            "term": term,
            "retmax": str(retmax),
            "retmode": "json",
            "sort": sort,
        }
        if mindate or maxdate:
            params.update(datetype="pdat", mindate=mindate or "1800", maxdate=maxdate or "3000")
        raw = self._call("esearch.fcgi", **params)
        try:
            res = json.loads(raw)["esearchresult"]
        except (json.JSONDecodeError, KeyError) as e:
            raise ExternalServiceError(f"esearch 回應格式錯誤：{e}") from e
        if "ERROR" in res:
            raise ExternalServiceError(f"esearch 錯誤：{res['ERROR']}")
        return {
            "term": term,
            "query_translation": res.get("querytranslation", ""),
            "count": int(res.get("count", 0)),
            "pmids": list(res.get("idlist", [])),
            "warnings": res.get("warninglist", {}),
        }

    # ------------------------------------------------------------ fetch

    def fetch(self, pmids: list[str]) -> list[Article]:
        pmids = [p.strip() for p in pmids if p.strip()]
        bad = [p for p in pmids if not p.isdigit()]
        if bad:
            raise ValueError(f"PMID 必須為純數字：{bad}")
        articles: list[Article] = []
        for i in range(0, len(pmids), MAX_FETCH_BATCH):
            batch = pmids[i : i + MAX_FETCH_BATCH]
            raw = self._call("efetch.fcgi", db="pubmed", id=",".join(batch), retmode="xml")
            articles.extend(parse_efetch_xml(raw))
        return articles

    def fetch_fulltext(self, pmid: str) -> str:
        raise FullTextNotAvailable("MVP 僅支援 abstract；全文（PMC OA）於第二階段實作")


# ---------------------------------------------------------------- XML parsing


def _text(el: ET.Element | None) -> str:
    return " ".join("".join(el.itertext()).split()) if el is not None else ""


def _year(article: ET.Element) -> str | None:
    pd = article.find("Journal/JournalIssue/PubDate")
    if pd is None:
        return None
    y = pd.findtext("Year")
    if y:
        return y
    medline = pd.findtext("MedlineDate") or ""  # 例："2015 Nov-Dec"
    return medline[:4] if medline[:4].isdigit() else None


def parse_efetch_xml(raw: bytes) -> list[Article]:
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise ExternalServiceError(f"efetch XML 無法解析：{e}") from e

    out: list[Article] = []
    for pa in root.findall("PubmedArticle"):
        mc = pa.find("MedlineCitation")
        art = mc.find("Article") if mc is not None else None
        if mc is None or art is None:
            continue
        parts = []
        for at in art.findall("Abstract/AbstractText"):
            label = at.get("Label")
            body = _text(at)
            parts.append(f"{label}: {body}" if label else body)
        authors = []
        for au in art.findall("AuthorList/Author"):
            last, init = au.findtext("LastName"), au.findtext("Initials")
            if last:
                authors.append(f"{last} {init}" if init else last)
            elif au.findtext("CollectiveName"):
                authors.append(au.findtext("CollectiveName") or "")
        doi = None
        for aid in pa.findall("PubmedData/ArticleIdList/ArticleId"):
            if aid.get("IdType") == "doi":
                doi = aid.text
        out.append(
            Article(
                pmid=mc.findtext("PMID") or "",
                title=_text(art.find("ArticleTitle")),
                abstract="\n".join(parts),
                journal=art.findtext("Journal/Title") or "",
                year=_year(art),
                authors=authors,
                publication_types=[
                    _text(x) for x in art.findall("PublicationTypeList/PublicationType")
                ],
                doi=doi,
                mesh_terms=[
                    _text(x) for x in mc.findall("MeshHeadingList/MeshHeading/DescriptorName")
                ],
                registry_ids=[
                    x.text or ""
                    for x in art.findall(
                        "DataBankList/DataBank/AccessionNumberList/AccessionNumber"
                    )
                ],
            )
        )
    return out


# ---------------------------------------------------------------- CLI


def _pmids_from_stdin() -> list[str]:
    data = read_stdin_json()
    if data is None:
        return []
    if isinstance(data, dict) and "pmids" in data:
        return [str(p) for p in data["pmids"]]
    if isinstance(data, dict) and "result" in data and "pmids" in data["result"]:
        return [str(p) for p in data["result"]["pmids"]]
    if isinstance(data, list):
        return [str(p) for p in data]
    raise ValueError("stdin JSON 需含 pmids 陣列")


def main(argv: list[str] | None = None, client: PubMedClient | None = None) -> int:
    ap = argparse.ArgumentParser(prog=TOOL, description="PubMed E-utilities client")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("--term", required=True)
    s.add_argument("--retmax", type=int, default=20)
    s.add_argument("--mindate")
    s.add_argument("--maxdate")
    s.add_argument("--sort", default="relevance", choices=["relevance", "pub_date"])
    f = sub.add_parser("fetch")
    f.add_argument("--pmids", help="逗號分隔；省略則從 stdin JSON 讀取")
    args = ap.parse_args(argv)

    client = client or PubMedClient()
    try:
        if args.cmd == "search":
            res = client.search(args.term, args.retmax, args.mindate, args.maxdate, args.sort)
            log(TOOL, f"count={res['count']} returned={len(res['pmids'])}")
            emit({"tool": TOOL, "action": "search", "result": res})
            if res["count"] == 0:
                raise GuardrailError("檢索結果 0 筆")
            return EXIT_OK

        pmids = args.pmids.split(",") if args.pmids else _pmids_from_stdin()
        if not pmids:
            raise ValueError("未提供 PMID")
        arts = client.fetch(pmids)
        found = {a.pmid for a in arts}
        missing = [p for p in pmids if p.strip() not in found]
        emit(
            {
                "tool": TOOL,
                "action": "fetch",
                "result": {"articles": [asdict(a) for a in arts], "missing_pmids": missing},
            }
        )
        if missing:
            raise GuardrailError(f"PubMed 查無以下 PMID：{missing}")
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
