"""session 狀態機與 verify_output 護欄的整合測試。

來源資料為錄製的 EMPA-REG OUTCOME（PMID 26378978 / NCT01131676）；臨床問題為合成病例。
stats 期望值手算：CER 282/2333 = 0.12087、EER 490/4687 = 0.10455，ARR 0.01633 → NNT ⌈61.2⌉ = 62。
"""

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from tools import ctgov_client, session, stats_calc, verify_output
from tools._common import GuardrailError
from tools.pubmed_client import parse_efetch_xml

FIX = Path(__file__).parent / "fixtures"
DISCLAIMER = (
    "> 本內容為實證文獻整理之決策輔助資訊，不構成醫療建議或醫囑。\n"
    "> 臨床決策應由具執照之醫療人員依病人個別狀況判斷。"
)
ATTRIBUTION = (
    "> 文獻書目與摘要資料：Courtesy of the U.S. National Library of Medicine（PubMed）。"
    "試驗登錄資料來自 ClinicalTrials.gov。\n"
    "> 本內容反映檢索當下的資料，可能不是 NLM 最新版本；NLM 與 NCBI 未審閱或背書本工具及其內容。\n"
    "> NCBI 免責與版權聲明：https://www.ncbi.nlm.nih.gov/home/about/policies/"
)
ASK_OUTPUT = {
    "question_type": "therapy",
    "pico": {
        "P": "T2DM with established CVD",
        "I": "empagliflozin",
        "C": "placebo",
        "O": "3-point MACE",
    },
    "search_strategy": {"pubmed": "empagliflozin[tiab] AND randomized controlled trial[pt]"},
}


@pytest.fixture
def state() -> dict:
    s = session.new_session(
        "65歲男性，第二型糖尿病合併冠心病，加上 empagliflozin 能否減少心血管事件？"
    )
    (art,) = parse_efetch_xml((FIX / "pubmed_efetch_26378978.xml").read_bytes())
    session.add_sources(
        s,
        {
            "tool": "pubmed_client",
            "action": "fetch",
            "result": {"articles": [asdict(art)], "missing_pmids": []},
        },
    )
    ct = ctgov_client.summarize(json.loads((FIX / "ctgov_NCT01131676.json").read_text()))
    session.add_sources(s, {"tool": "ctgov_client", "action": "get", "result": ct})
    session.add_sources(
        s,
        {"tool": "stats_calc", "result": stats_calc.therapy_from_counts(282, 2333, 490, 4687)},
        label="3-point MACE",
    )
    return s


def approved(state: dict) -> dict:
    session.set_step(state, "ask", ASK_OUTPUT)
    session.approve(state, "ask", by="Dr. Test")
    session.set_step(
        state,
        "acquire",
        {
            "candidates": [
                {"pmid": "26378978", "decision": "include"},
                {"nct_id": "NCT01131676", "decision": "include"},
            ]
        },
    )
    session.approve(state, "acquire", by="Dr. Test")
    return state


GOOD_REPORT = f"""# EBM 摘要：empagliflozin 與心血管事件

## 結論

【證據】在高心血管風險的第二型糖尿病病人，empagliflozin 相較 placebo 降低主要複合心血管事件
（10.5% vs 12.1%；hazard ratio 0.86，95% CI 0.74 to 0.99）[PMID: 26378978] (abstract only)。

【推論】以試驗事件率換算，ARR 約 1.6%，NNT 62。

試驗登錄之主要結果與文獻一致：安慰劑組 12.1% [NCT01131676]。

| 結果 | Empagliflozin | Placebo | 來源 |
|---|---|---|---|
| 3-point MACE | 10.5% | 12.1% | [PMID: 26378978] |

{ATTRIBUTION}

{DISCLAIMER}
"""


class TestSession:
    def test_scopus_output_cannot_be_registered_as_source(self):
        s = session.new_session("SGLT2i 能否降低心衰竭住院？")
        payload = {"tool": "scopus_client", "action": "search", "result": {"records": []}}
        with pytest.raises(ValueError, match="pubmed_client fetch"):
            session.add_sources(s, payload)

    def test_init_scrubs_phi(self):
        s = session.new_session("病歷號：12345678，2024/03/05 胸痛入院")
        assert "12345678" not in s["question"]["text"]
        assert s["question"]["deidentified"] is True

    def test_init_blocks_unlabelled_name(self):
        with pytest.raises(GuardrailError):
            session.new_session("張美玲今天回診，想問 statin")

    def test_cannot_skip_breakpoint(self, state):
        session.set_step(state, "ask", ASK_OUTPUT)
        with pytest.raises(GuardrailError):  # ask 尚未 approve
            session.set_step(state, "acquire", {"candidates": []})

    def test_breakpoint_requires_named_approver(self, state):
        session.set_step(state, "ask", ASK_OUTPUT)
        with pytest.raises(ValueError):
            session.approve(state, "ask", by=" ")

    def test_ask_requires_question_type(self, state):
        with pytest.raises(ValueError):
            session.set_step(state, "ask", {"pico": {}})

    def test_acquire_rejects_unfetched_candidate(self, state):
        session.set_step(state, "ask", ASK_OUTPUT)
        session.approve(state, "ask", by="Dr. Test")
        with pytest.raises(GuardrailError):
            session.set_step(state, "acquire", {"candidates": [{"pmid": "11111111"}]})

    def test_upstream_change_invalidates_downstream(self, state):
        approved(state)
        session.set_step(state, "ask", ASK_OUTPUT)
        assert state["steps"]["ask"]["status"] == "pending_review"
        assert state["steps"]["acquire"]["status"] == "stale"
        with pytest.raises(GuardrailError):
            session.require(state, "acquire")

    def test_included_list_from_candidates(self, state):
        approved(state)
        assert state["steps"]["acquire"]["included"] == ["26378978", "NCT01131676"]

    def test_stats_source_ids(self, state):
        assert state["sources"]["stats"][0]["id"] == "S1"
        assert state["sources"]["stats"][0]["result"]["nnt"]["value"] == 62


class TestVerify:
    def test_good_report_passes(self, state):
        r = verify_output.verify(GOOD_REPORT, approved(state))
        assert r["ok"], r["violations"]
        assert r["summary"]["numbers_checked"] >= 8

    def test_fabricated_pmid(self, state):
        bad = GOOD_REPORT.replace("[PMID: 26378978] (abstract", "[PMID: 12345678] (abstract")
        r = verify_output.verify(bad, approved(state))
        assert any(v["check"] == "C1_citation_exists" for v in r["violations"])

    def test_fabricated_nct(self, state):
        r = verify_output.verify(GOOD_REPORT.replace("NCT01131676", "NCT09999999"), approved(state))
        assert any(v["check"] == "C1_citation_exists" for v in r["violations"])

    def test_cited_but_not_included(self, state):
        approved(state)
        state["steps"]["acquire"]["included"] = ["NCT01131676"]
        r = verify_output.verify(GOOD_REPORT, state)
        assert any(v["check"] == "C2_citation_included" for v in r["violations"])

    def test_fabricated_number(self, state):
        bad = GOOD_REPORT.replace("hazard ratio 0.86", "hazard ratio 0.78")
        r = verify_output.verify(bad, approved(state))
        nums = [v for v in r["violations"] if v["check"] == "C3_number_traceable"]
        assert len(nums) == 1 and "0.78" in nums[0]["detail"]

    def test_mental_arithmetic_rejected(self, state):
        # 未經 stats_calc 的心算 NNT（例如錯算成 60）必須被攔下
        bad = GOOD_REPORT.replace("NNT 62", "NNT 60")
        r = verify_output.verify(bad, approved(state))
        assert any(
            "60" in v["detail"] for v in r["violations"] if v["check"] == "C3_number_traceable"
        )

    def test_number_from_uncited_paragraph(self, state):
        # 3.1 年出現在摘要中，但本段未引用 → 不得使用
        bad = GOOD_REPORT.replace("ARR 約 1.6%，NNT 62。", "ARR 約 1.6%，NNT 62，追蹤 3.1 年。")
        r = verify_output.verify(bad, approved(state))
        assert any("3.1" in v["detail"] for v in r["violations"])

    def test_missing_abstract_only_flag(self, state):
        r = verify_output.verify(GOOD_REPORT.replace(" (abstract only)", ""), approved(state))
        assert any(v["check"] == "C4_abstract_only_flag" for v in r["violations"])

    def test_missing_disclaimer(self, state):
        r = verify_output.verify(GOOD_REPORT.replace(DISCLAIMER, ""), approved(state))
        assert any(v["check"] == "C5_disclaimer" for v in r["violations"])

    def test_missing_nlm_attribution(self, state):
        r = verify_output.verify(GOOD_REPORT.replace(ATTRIBUTION, ""), approved(state))
        assert any(v["check"] == "C8_nlm_attribution" for v in r["violations"])

    def test_attribution_not_required_without_pubmed_citation(self, state):
        report = (
            "試驗登錄之主要結果：安慰劑組 12.1% [NCT01131676]。\n\n" + DISCLAIMER + "\n"
        )
        r = verify_output.verify(report, approved(state))
        assert not any(v["check"] == "C8_nlm_attribution" for v in r["violations"])

    def test_direct_order(self, state):
        bad = GOOD_REPORT + "\n請給予 empagliflozin 10 mg 每日一次。\n"
        r = verify_output.verify(bad, approved(state))
        assert any(v["check"] == "C6_no_direct_order" for v in r["violations"])

    def test_phi_in_output(self, state):
        bad = GOOD_REPORT + "\n病歷號：87654321\n"
        r = verify_output.verify(bad, approved(state))
        assert any(v["check"] == "C7_no_phi" for v in r["violations"])


class TestCLI:
    def test_end_to_end_cli(self, tmp_path, monkeypatch, capsys, state):
        p = tmp_path / "state.json"
        session.save(approved(state), p)
        rpt = tmp_path / "r.md"
        rpt.write_text(GOOD_REPORT, encoding="utf-8")
        assert verify_output.main([str(rpt), "--state", str(p)]) == 0
        rpt.write_text(GOOD_REPORT.replace("0.86", "0.66"), encoding="utf-8")
        assert verify_output.main([str(rpt), "--state", str(p)]) == 3

    def test_require_cli_exit_3(self, tmp_path, capsys, state):
        p = tmp_path / "state.json"
        session.save(state, p)
        assert session.main(["--state", str(p), "require", "ask"]) == 3


class TestAppraiseQuotes:
    def _appraise(self, quote: str, ref: str = "26378978") -> dict:
        return {
            "studies": [
                {
                    "ref": ref,
                    "design": "RCT",
                    "tool": "RoB 2",
                    "domains": [
                        {
                            "name": "D1 randomization",
                            "judgment": "some_concerns",
                            "support_quote": quote,
                        }
                    ],
                }
            ]
        }

    def test_verbatim_quote_accepted(self, state):
        approved(state)
        q = "We randomly assigned patients to receive 10 mg or 25 mg of empagliflozin or placebo"
        session.set_step(state, "appraise", self._appraise(q))
        assert state["steps"]["appraise"]["status"] == "done"

    def test_paraphrased_quote_rejected(self, state):
        approved(state)
        with pytest.raises(GuardrailError):
            session.set_step(
                state, "appraise", self._appraise("Allocation was concealed centrally")
            )

    def test_appraising_excluded_study_rejected(self, state):
        approved(state)
        state["steps"]["acquire"]["included"] = ["NCT01131676"]
        with pytest.raises(GuardrailError):
            session.set_step(state, "appraise", self._appraise("placebo"))


# ---------------------------------------------------------------- 醫師版／病人版拆檔
# 規格（使用者 2026-12-07 決定）：4_apply 產出兩份 Markdown，各自過護欄。
# 病人版：不放文獻編號、不用專業統計術語（C9）；數字只能來自 stats_calc 或問題本身（C3 既有規則）。
# 數字期望值：EMPA-REG 對照組 282/2333 = 12.1%、治療組 490/4687 = 10.5%、NNT 62（見 stats S1）。

PATIENT_REPORT = f"""# 給您的說明：這個藥能不能減少心血管事件？

每 100 位像您這樣的人，不吃這個藥，約有 12.1 位會發生心臟病發作、中風或心血管死亡；
吃這個藥的話，約有 10.5 位。

換句話說，大約每 62 位吃藥的人，就有 1 位因此避免一次這樣的事件。

## 可能的壞處
生殖器感染較常見，請和醫師討論。

## 您可以問醫師的問題
- 對我來說最在意的是什麼？

{DISCLAIMER}
"""


def apply_output(clinician: str = GOOD_REPORT, patient: str = PATIENT_REPORT) -> dict:
    return {
        "reports": {
            "clinician": {"path": "reports/clinician.md", "markdown": clinician},
            "patient": {"path": "reports/patient.md", "markdown": patient},
        }
    }


def ready_for_apply(state: dict) -> dict:
    approved(state)
    session.set_step(state, "appraise", {"studies": []})
    return state


class TestPatientAudience:
    def test_patient_report_passes(self, state):
        r = verify_output.verify(PATIENT_REPORT, approved(state), audience="patient")
        assert r["ok"], r["violations"]

    @pytest.mark.parametrize(
        "jargon", ["hazard ratio 0.86", "HR 0.86", "95% CI", "GRADE 中等", "NNT 62", "p<0.05"]
    )
    def test_jargon_rejected(self, state, jargon):
        bad = PATIENT_REPORT.replace("換句話說", f"（{jargon}）換句話說")
        r = verify_output.verify(bad, approved(state), audience="patient")
        assert any(v["check"] == "C9_patient_plain_language" for v in r["violations"])

    def test_citation_ids_rejected(self, state):
        bad = PATIENT_REPORT.replace("換句話說", "[PMID: 26378978] 換句話說")
        r = verify_output.verify(bad, approved(state), audience="patient")
        assert any(v["check"] == "C9_patient_plain_language" for v in r["violations"])

    def test_clinician_report_may_use_jargon(self, state):
        r = verify_output.verify(GOOD_REPORT, approved(state), audience="clinician")
        assert not any(v["check"] == "C9_patient_plain_language" for v in r["violations"])

    def test_unknown_audience(self, state):
        with pytest.raises(ValueError):
            verify_output.verify(GOOD_REPORT, approved(state), audience="nurse")


class TestApplyTwoReports:
    def test_both_reports_pass(self, state):
        ready_for_apply(state)
        session.set_step(state, "apply", apply_output())
        out = state["steps"]["apply"]["output"]
        assert state["steps"]["apply"]["status"] == "done"
        assert out["verify"]["clinician"]["ok"] and out["verify"]["patient"]["ok"]

    def test_missing_patient_report(self, state):
        ready_for_apply(state)
        bad = apply_output()
        del bad["reports"]["patient"]
        with pytest.raises(ValueError, match="patient"):
            session.set_step(state, "apply", bad)

    def test_patient_report_failing_guardrail_blocks(self, state):
        ready_for_apply(state)
        bad = apply_output(patient=PATIENT_REPORT.replace("換句話說", "（HR 0.86）換句話說"))
        with pytest.raises(GuardrailError, match="patient"):
            session.set_step(state, "apply", bad)
        assert state["steps"]["apply"]["status"] == "not_started"
