"""pubmed_client / ctgov_client 測試：以錄製的真實回應（tests/fixtures/）為主，不打網路。

期望值取自原始文獻：Zinman B, et al. NEJM 2015;373:2117-28（EMPA-REG OUTCOME, PMID 26378978）。
"""

import json
from pathlib import Path

import pytest

from tools import ctgov_client, pubmed_client
from tools._common import ExternalServiceError, RateLimiter

FIX = Path(__file__).parent / "fixtures"


def fake_getter(routes: dict[str, bytes | Exception]):
    calls = []

    def _get(url: str, params: dict[str, str]) -> bytes:
        calls.append((url, params))
        for key, resp in routes.items():
            if key in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        raise AssertionError(f"unexpected url {url}")

    _get.calls = calls
    return _get


def no_wait() -> RateLimiter:
    return RateLimiter(1e9)


# ---------------------------------------------------------------- PubMed


@pytest.fixture
def pm():
    getter = fake_getter(
        {
            "esearch": (FIX / "pubmed_esearch.json").read_bytes(),
            "efetch": (FIX / "pubmed_efetch_26378978.xml").read_bytes(),
        }
    )
    return pubmed_client.PubMedClient(api_key="", email="", getter=getter, limiter=no_wait())


def test_search_parses_ids(pm):
    r = pm.search("empagliflozin")
    assert r["count"] == 33
    assert len(r["pmids"]) == 5
    assert "randomized controlled trial" in r["query_translation"]


def test_fetch_parses_empareg(pm):
    (a,) = pm.fetch(["26378978"])
    assert a.pmid == "26378978"
    assert a.title.startswith("Empagliflozin, Cardiovascular Outcomes, and Mortality")
    assert a.year == "2015"
    assert a.doi == "10.1056/NEJMoa1504720"
    assert a.authors[0] == "Zinman B"
    assert "Randomized Controlled Trial" in a.publication_types
    assert "NCT01131676" in a.registry_ids
    assert a.text_scope == "abstract_only"
    # 原文摘要數字
    assert "490 of 4687" in a.abstract
    assert "0.74 to 0.99" in a.abstract


def test_fetch_rejects_non_numeric_pmid(pm):
    with pytest.raises(ValueError):
        pm.fetch(["PMID123"])


def test_fulltext_reserved(pm):
    with pytest.raises(pubmed_client.FullTextNotAvailable):
        pm.fetch_fulltext("26378978")


def test_api_key_is_sent_and_raises_rate():
    getter = fake_getter({"esearch": (FIX / "pubmed_esearch.json").read_bytes()})
    c = pubmed_client.PubMedClient(api_key="dummy", email="", getter=getter)
    assert c._limiter.interval == pytest.approx(0.1)
    c._limiter = no_wait()
    c.search("x")
    assert getter.calls[0][1]["api_key"] == "dummy"


def test_cli_search_zero_hits_is_guardrail(capsys):
    getter = fake_getter({"esearch": (FIX / "pubmed_esearch_empty.json").read_bytes()})
    c = pubmed_client.PubMedClient(api_key="", email="", getter=getter, limiter=no_wait())
    assert pubmed_client.main(["search", "--term", "zzz"], client=c) == 3


def test_cli_fetch_missing_pmid_is_guardrail(pm, capsys):
    assert pubmed_client.main(["fetch", "--pmids", "26378978,99999999"], client=pm) == 3
    out = json.loads(capsys.readouterr().out)
    assert out["result"]["missing_pmids"] == ["99999999"]


def test_cli_network_failure_exit_2(capsys):
    getter = fake_getter({"esearch": ExternalServiceError("HTTP 503")})
    c = pubmed_client.PubMedClient(api_key="", email="", getter=getter, limiter=no_wait())
    assert pubmed_client.main(["search", "--term", "x"], client=c) == 2


# ---------------------------------------------------------------- ClinicalTrials.gov


@pytest.fixture
def ct():
    getter = fake_getter(
        {
            "/studies/NCT01131676": (FIX / "ctgov_NCT01131676.json").read_bytes(),
            "/studies/NCT99999999": ExternalServiceError("HTTP 404 from x"),
            "/studies": (FIX / "ctgov_search.json").read_bytes(),
        }
    )
    return ctgov_client.CTGovClient(getter=getter, limiter=no_wait())


def test_ctgov_get_empareg(ct):
    s = ct.get("nct01131676")
    assert s["nct_id"] == "NCT01131676"
    assert "EMPA-REG OUTCOME" in s["brief_title"]  # 此筆登錄未填 acronym 欄位
    assert s["overall_status"] == "COMPLETED"
    assert s["phases"] == ["PHASE3"]
    assert s["has_results"] is True
    assert "MACE" in s["primary_outcomes"][0]["measure"]
    primary = s["results"]["outcome_measures"][0]
    placebo = next(v for v in primary["values"] if v["group"] == "Placebo")
    assert placebo["value"] == "12.1"  # 與 NEJM 摘要 12.1% 一致


def test_ctgov_not_found_is_guardrail(ct, capsys):
    assert ctgov_client.main(["get", "--nct", "NCT99999999"], client=ct) == 3


def test_ctgov_bad_format_is_usage_error(ct, capsys):
    assert ctgov_client.main(["get", "--nct", "NCT123"], client=ct) == 1


def test_ctgov_search(ct):
    r = ct.search(cond="type 2 diabetes", intr="empagliflozin", status=["COMPLETED"], page_size=3)
    assert r["total_count"] == 170
    assert len(r["studies"]) == 3
    assert all(s["results"] is None for s in r["studies"])


@pytest.mark.network
def test_live_pubmed_roundtrip():
    c = pubmed_client.PubMedClient()
    (a,) = c.fetch(["26378978"])
    assert "Empagliflozin" in a.title


@pytest.mark.network
def test_live_ctgov():
    assert ctgov_client.CTGovClient().get("NCT01131676")["has_results"]
