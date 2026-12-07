"""scopus_client 測試：Scopus 僅作檢索輔助（discovery only）。

規格（Elsevier API Service Agreement §2.4、Scopus policy；使用者 2026-12-07 決定）：
- 只取書目欄位，絕不保留摘要（dc:description）。
- 可引用的依據一律回到 PubMed：有 PMID 直接用；只有 DOI 時以 PubMed 反查 PMID；
  兩者皆無 → unresolved，不可進入可引用來源。
fixture 為依官方範例結構合成，見 fixtures/scopus_search_synthetic.json 的 _note。
"""

import json
from pathlib import Path

import pytest

from tools import scopus_client
from tools._common import EXIT_GUARDRAIL, EXIT_OK, ExternalServiceError, RateLimiter

FIX = Path(__file__).parent / "fixtures"


def fake_get(resp: bytes | Exception):
    calls = []

    def _get(url, params, headers=None):
        calls.append((url, params, headers or {}))
        if isinstance(resp, Exception):
            raise resp
        return resp

    _get.calls = calls
    return _get


class FakePubMed:
    """DOI → PMID 反查的替身：只認得 fixture 中第二筆的 DOI。"""

    def __init__(self, table: dict[str, str]):
        self.table = table
        self.terms = []

    def search(self, term, retmax=20, **_):
        self.terms.append(term)
        for doi, pmid in self.table.items():
            if doi in term:
                return {"count": 1, "pmids": [pmid]}
        return {"count": 0, "pmids": []}


def client(resp, key="test-key", insttoken=None):
    return scopus_client.ScopusClient(
        api_key=key, insttoken=insttoken, getter=fake_get(resp), limiter=RateLimiter(1e9)
    )


@pytest.fixture
def search_raw():
    return (FIX / "scopus_search_synthetic.json").read_bytes()


class TestSearch:
    def test_sends_key_in_header_not_query(self, search_raw):
        c = client(search_raw)
        c.search("TITLE-ABS-KEY(empagliflozin)")
        url, params, headers = c._get.calls[0]
        assert url == "https://api.elsevier.com/content/search/scopus"
        assert headers["X-ELS-APIKey"] == "test-key"
        assert "apiKey" not in params and "test-key" not in json.dumps(params)
        assert "X-ELS-Insttoken" not in headers

    def test_insttoken_header_when_given(self, search_raw):
        c = client(search_raw, insttoken="tok")
        c.search("TITLE-ABS-KEY(x)")
        assert c._get.calls[0][2]["X-ELS-Insttoken"] == "tok"

    def test_requests_metadata_fields_only(self, search_raw):
        c = client(search_raw)
        c.search("TITLE-ABS-KEY(x)")
        fields = c._get.calls[0][1]["field"].split(",")
        assert "dc:description" not in fields
        assert {"prism:doi", "pubmed-id", "dc:title"} <= set(fields)

    def test_parses_records_and_drops_abstract(self, search_raw):
        res = client(search_raw).search("TITLE-ABS-KEY(x)")
        assert res["total"] == 3
        first = res["records"][0]
        assert first == {
            "scopus_id": "90000000001",
            "eid": "2-s2.0-90000000001",
            "doi": "10.1056/NEJMoa1504720",
            "pmid": "26378978",
            "title": "Empagliflozin, Cardiovascular Outcomes, and Mortality in Type 2 Diabetes",
            "first_author": "Zinman B.",
            "journal": "New England Journal of Medicine",
            "cover_date": "2015-11-26",
            "doc_type": "Article",
            "cited_by": 9999,
        }
        assert "SHOULD NEVER BE KEPT" not in json.dumps(res)

    def test_empty_result_set(self):
        res = client((FIX / "scopus_search_empty.json").read_bytes()).search("TITLE-ABS-KEY(x)")
        assert res["total"] == 0 and res["records"] == []

    def test_count_capped_at_standard_view_max(self, search_raw):
        c = client(search_raw)
        c.search("TITLE-ABS-KEY(x)", count=500)
        assert c._get.calls[0][1]["count"] == "200"

    def test_missing_key_is_usage_error(self, search_raw):
        with pytest.raises(ValueError, match="SCOPUS_API_KEY"):
            client(search_raw, key=None).search("TITLE-ABS-KEY(x)")

    @pytest.mark.parametrize(
        "code,hint", [(401, "API key"), (403, "授權"), (429, "配額")]
    )
    def test_http_errors_explained(self, code, hint):
        err = ExternalServiceError(f"HTTP {code} from https://api.elsevier.com/content/search/scopus")
        with pytest.raises(ExternalServiceError, match=hint):
            client(err).search("TITLE-ABS-KEY(x)")


class TestResolve:
    def test_resolution_to_pubmed(self, search_raw):
        res = client(search_raw).search("TITLE-ABS-KEY(x)")
        pm = FakePubMed({"10.1000/example.doi": "11111111"})
        out = scopus_client.resolve_pmids(res, pm)
        assert out["pmids"] == ["26378978", "11111111"]
        assert out["records"][1]["pmid"] == "11111111"
        assert out["records"][1]["pmid_source"] == "pubmed_doi_lookup"
        assert out["records"][0]["pmid_source"] == "scopus"
        assert [r["eid"] for r in out["unresolved"]] == ["2-s2.0-90000000003"]
        # 已有 PMID 的不再反查；無 DOI 的無從反查
        assert pm.terms == ['"10.1000/example.doi"[doi]']


class TestCli:
    def test_search_output_pipes_into_pubmed_fetch(self, search_raw, capsys):
        rc = scopus_client.main(
            ["search", "--query", "TITLE-ABS-KEY(x)", "--resolve-pmid"],
            client=client(search_raw),
            pubmed=FakePubMed({}),
        )
        out = json.loads(capsys.readouterr().out)
        assert rc == EXIT_OK
        assert out["tool"] == "scopus_client"
        assert out["result"]["pmids"] == ["26378978"]  # pubmed_client fetch 讀 result.pmids
        assert "Scopus" in out["result"]["source_note"]

    def test_zero_results_is_guardrail_exit(self, capsys):
        rc = scopus_client.main(
            ["search", "--query", "TITLE-ABS-KEY(x)"],
            client=client((FIX / "scopus_search_empty.json").read_bytes()),
        )
        assert rc == EXIT_GUARDRAIL


@pytest.mark.network
def test_live_search():
    c = scopus_client.ScopusClient()
    if not c.api_key:
        pytest.skip("未設定 SCOPUS_API_KEY")
    res = c.search('TITLE-ABS-KEY(empagliflozin) AND DOI("10.1056/NEJMoa1504720")', count=5)
    assert any(r["doi"] and r["doi"].lower() == "10.1056/nejmoa1504720" for r in res["records"])
