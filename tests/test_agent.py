"""agent/llm_adapter 與 agent/runner 測試：LLM 以腳本化假回應取代，PubMed / CT.gov 用錄製 fixture。

期望值來自 fixture 本身（EMPA-REG 摘要登錄 NCT01131676；試驗搜尋 fixture 3 筆），不是先跑程式再抄。
"""

import json
from pathlib import Path

import pytest

from agent import llm_adapter, runner
from tests.test_clients import FIX, fake_getter, no_wait
from tools import ctgov_client, pubmed_client, session
from tools._common import ExternalServiceError, GuardrailError

QUESTION = "68歲男性，第二型糖尿病合併冠心病。加上 empagliflozin 能否減少心血管事件與死亡？"
ASK_JSON = {
    "question_type": "therapy",
    "pico": {
        "P": {"text": "T2DM with established CVD"},
        "I": {"text": "empagliflozin"},
        "C": {"text": "placebo"},
        "O": [{"text": "3-point MACE"}],
    },
    "search_strategy": {
        "pubmed": "empagliflozin[tiab] AND randomized controlled trial[pt]",
        "pubmed_count": 999,  # 模型自填的數字必須被 runner 實測值覆蓋
        "ctgov": {"cond": "type 2 diabetes", "intr": "empagliflozin"},
    },
}
# 合成 esearch：一篇真實（有 efetch fixture）、一篇 efetch 查無
ESEARCH = json.dumps(
    {
        "esearchresult": {
            "count": "2",
            "idlist": ["26378978", "11111111"],
            "querytranslation": "empagliflozin[tiab] AND randomized controlled trial[pt]",
        }
    }
).encode()


def scripted(*replies: str):
    """假 LLM：依序回覆；記錄收到的 prompt。"""
    calls: list[tuple[str, str]] = []
    it = iter(replies)

    def _llm(system: str, prompt: str) -> str:
        calls.append((system, prompt))
        return next(it)

    _llm.calls = calls
    return _llm


def fake_poster(response: dict):
    calls = []

    def _post(url: str, headers: dict[str, str], body: bytes) -> bytes:
        calls.append((url, headers, json.loads(body)))
        return json.dumps(response).encode()

    _post.calls = calls
    return _post


# ---------------------------------------------------------------- adapter


def cfg(provider: str, base: str | None = None) -> llm_adapter.LLMConfig:
    return llm_adapter.LLMConfig(
        provider=provider,
        model="m",
        base_url=base or llm_adapter.DEFAULT_BASE[provider],
        api_key="k",
    )


class TestAdapter:
    def test_anthropic_wire_format(self):
        post = fake_poster(
            {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "usage": {}}
        )
        c = llm_adapter.complete("sys", "q", cfg("anthropic"), post)
        url, headers, body = post.calls[0]
        assert c.text == "hi"
        assert url.endswith("/v1/messages")
        assert headers["x-api-key"] == "k" and headers["anthropic-version"]
        assert body["system"] == "sys" and body["messages"][0]["content"] == "q"
        assert "temperature" not in body  # 新版 API 不接受取樣參數

    def test_openai_and_gemini_wire_format(self):
        post = fake_poster({"choices": [{"message": {"content": "a"}, "finish_reason": "stop"}]})
        assert llm_adapter.complete("s", "q", cfg("openai"), post).text == "a"
        assert post.calls[0][0].endswith("/chat/completions")
        assert post.calls[0][2]["messages"][0] == {"role": "system", "content": "s"}
        post = fake_poster({"candidates": [{"content": {"parts": [{"text": "b"}]}}]})
        assert llm_adapter.complete("s", "q", cfg("gemini"), post).text == "b"
        assert post.calls[0][0].endswith("/v1beta/models/m:generateContent")

    def test_phi_never_leaves_machine(self):
        post = fake_poster({})
        with pytest.raises(GuardrailError, match="PHI"):
            llm_adapter.complete("s", "身分證 A123456789 胸痛", cfg("anthropic"), post)
        assert post.calls == []  # 沒有送出任何請求

    def test_local_endpoint_skips_phi_guard(self):
        post = fake_poster({"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
        local = cfg("openai", "http://localhost:11434/v1")
        assert llm_adapter.complete("s", "身分證 A123456789", local, post).text == "ok"

    def test_refusal_and_truncation(self):
        refused = fake_poster({"content": [], "stop_reason": "refusal", "stop_details": {}})
        with pytest.raises(GuardrailError, match="拒答"):
            llm_adapter.complete("s", "q", cfg("anthropic"), refused)
        cut = fake_poster({"content": [{"type": "text", "text": "{"}], "stop_reason": "max_tokens"})
        with pytest.raises(ExternalServiceError, match="截斷"):
            llm_adapter.complete("s", "q", cfg("anthropic"), cut)

    def test_extract_json(self):
        assert llm_adapter.extract_json('說明 {x}\n```json\n{"a": 1}\n```') == {"a": 1}
        with pytest.raises(GuardrailError):
            llm_adapter.extract_json("no json here")

    def test_config_from_env(self, monkeypatch):
        for k in ("EBM_LLM_PROVIDER", "EBM_LLM_MODEL", "EBM_LLM_BASE_URL", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(k, raising=False)
        with pytest.raises(ValueError, match="EBM_LLM_PROVIDER"):
            llm_adapter.config_from_env()
        with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
            llm_adapter.config_from_env("anthropic")
        with pytest.raises(ValueError, match="EBM_LLM_MODEL"):
            llm_adapter.config_from_env("openai")
        monkeypatch.setenv("EBM_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
        c = llm_adapter.config_from_env("openai", "qwen3")
        assert c.is_local and c.api_key is None  # 地端不需金鑰


# ---------------------------------------------------------------- runner


@pytest.fixture
def clients():
    pm = pubmed_client.PubMedClient(
        api_key="",
        email="",
        getter=fake_getter(
            {
                "esearch": ESEARCH,
                "efetch": (FIX / "pubmed_efetch_26378978.xml").read_bytes(),
            }
        ),
        limiter=no_wait(),
    )
    ct = ctgov_client.CTGovClient(
        getter=fake_getter(
            {
                "/studies/NCT01131676": (FIX / "ctgov_NCT01131676.json").read_bytes(),
                "/studies": (FIX / "ctgov_search.json").read_bytes(),
            }
        ),
        limiter=no_wait(),
    )
    return pm, ct


def card(decision="include", **extra) -> str:
    c = {"design": "RCT", "pico_match": {"P": True, "I": True, "C": True, "O": True}}
    return json.dumps({**c, "decision": decision, **extra})


class TestRunner:
    def test_ask_stops_at_breakpoint_with_measured_count(self, clients):
        s = session.new_session(QUESTION)
        llm = scripted(json.dumps(ASK_JSON))
        runner.run_ask(s, llm, clients[0])
        assert s["steps"]["ask"]["status"] == "pending_review"
        assert s["question_type"] == "therapy"
        ss = s["steps"]["ask"]["output"]["search_strategy"]
        assert ss["pubmed_count"] == 2  # esearch 實測，不是模型自填的 999
        assert "SOUL" in llm.calls[0][0] or "紅線" in llm.calls[0][0]
        with pytest.raises(GuardrailError):  # 未經醫師確認不能往下
            session.require(s, "ask")

    def test_ask_retries_once_then_fails(self, clients):
        s = session.new_session(QUESTION)
        runner.run_ask(s, scripted("not json", json.dumps(ASK_JSON)), clients[0])
        assert s["steps"]["ask"]["status"] == "pending_review"
        s = session.new_session(QUESTION)
        with pytest.raises(GuardrailError, match="兩次"):
            runner.run_ask(s, scripted("{}", '{"question_type": "x"}'), clients[0])

    def test_ask_refuses_to_overwrite_approved(self, clients):
        s = session.new_session(QUESTION)
        runner.run_ask(s, scripted(json.dumps(ASK_JSON)), clients[0])
        session.approve(s, "ask", by="Dr. Test")
        with pytest.raises(GuardrailError, match="--force"):
            runner.run_ask(s, scripted(json.dumps(ASK_JSON)), clients[0])

    def test_acquire_requires_approved_ask(self, clients):
        s = session.new_session(QUESTION)
        runner.run_ask(s, scripted(json.dumps(ASK_JSON)), clients[0])
        with pytest.raises(GuardrailError):
            runner.run_acquire(s, scripted(), *clients)

    def test_acquire_map_reduce(self, clients):
        s = session.new_session(QUESTION)
        runner.run_ask(s, scripted(json.dumps(ASK_JSON)), clients[0])
        session.approve(s, "ask", by="Dr. Test")
        # 1 篇文章 + 3 個未連結試驗 = 4 張卡；模型自帶的捏造 PMID 必須被丟棄
        llm = scripted(
            card(pmid="99999999"),
            card("exclude", exclusion_reason="wrong_population"),
            "garbage",
            "garbage",
            card("uncertain"),
        )
        out = runner.run_acquire(s, llm, *clients, retmax=5)
        assert s["steps"]["acquire"]["status"] == "pending_review"

        art = out["candidates"][0]
        assert art["pmid"] == "26378978"  # efetch fixture 只回這一篇
        assert art["linked"] == ["NCT01131676"]  # 摘要 registry_ids ↔ 試驗登錄
        assert art["found_by"] == ["pubmed", "ctgov"]
        ids = {c.get("pmid") or c.get("nct_id") for c in out["candidates"]}
        assert "99999999" not in ids
        assert ids == {"26378978", "NCT04183868", "NCT02489968", "NCT02686476"}
        # 每次 LLM 呼叫只看一筆，且看不到任何 ID
        for _, prompt in llm.calls:
            assert "26378978" not in prompt  # 摘要原文可能提到 NCT，但不會有 PMID 欄位
            assert '"pmid"' not in prompt and '"nct_id"' not in prompt
        failed = [c for c in out["candidates"] if "自動初篩失敗" in c.get("note", "")]
        assert len(failed) == 1 and failed[0]["decision"] == "uncertain"

        assert out["prisma_counts"] == {
            "identified": 5,  # 1 文章 + 3 搜尋試驗 + 1 摘要登錄試驗
            "duplicates_removed": 1,
            "screened": 4,
            "excluded": 1,
            "included": 1,
        }
        assert "PubMed 查無" in out["searches"][0]["note"]

    def test_acquire_respects_screen_cap(self, clients):
        s = session.new_session(QUESTION)
        runner.run_ask(s, scripted(json.dumps(ASK_JSON)), clients[0])
        session.approve(s, "ask", by="Dr. Test")
        out = runner.run_acquire(s, scripted(card()), *clients, retmax=5, max_screen=1)
        assert out["runner"]["screened_by_llm"] == 1
        assert [c["decision"] for c in out["candidates"][1:]] == ["uncertain"] * 3

    def test_cli_saves_state(self, clients, tmp_path: Path, capsys):
        p = tmp_path / "s.json"
        session.save(session.new_session(QUESTION), p)
        rc = runner.main(
            ["--state", str(p), "ask"], llm=scripted(json.dumps(ASK_JSON)), pubmed=clients[0]
        )
        assert rc == 0
        assert session.load(p)["steps"]["ask"]["status"] == "pending_review"
        rc = runner.main(
            ["--state", str(p), "acquire"], llm=scripted(), pubmed=clients[0], ctgov=clients[1]
        )
        assert rc == 3  # ask 未 approve
