"""stats_calc 測試。期望值一律取自教科書／已發表文獻，或由公式手算，不由程式輸出回抄。"""

import json

import pytest

from tools import stats_calc as sc


class TestTherapyFromRates:
    def test_claude_md_reference_values(self):
        # CLAUDE.md 規格：CER 0.20、EER 0.15 → ARR 0.05、RRR 0.25、NNT 20
        r = sc.therapy_from_rates(0.20, 0.15)
        assert r["arr"]["value"] == pytest.approx(0.05)
        assert r["rrr"]["value"] == pytest.approx(0.25)
        assert r["rr"]["value"] == pytest.approx(0.75)
        assert r["nnt"]["value"] == 20
        assert r["nnt"]["label"] == "NNT"

    def test_harm_gives_nnh(self):
        r = sc.therapy_from_rates(0.10, 0.15)
        assert r["nnt"]["label"] == "NNH"
        assert r["nnt"]["value"] == 20

    def test_nnt_rounds_up(self):
        # 1 / 0.03 = 33.33 → 教科書慣例無條件進位為 34
        assert sc.nnt_from_arr(0.03).value == 34

    def test_rejects_out_of_range(self):
        with pytest.raises(ValueError):
            sc.therapy_from_rates(1.2, 0.1)


class TestTherapyFromCounts:
    def test_point_estimates_and_wald_ci(self):
        # 20/100 vs 15/100；SE = sqrt(.2·.8/100 + .15·.85/100) = sqrt(0.002875) = 0.053619
        # 95% CI = 0.05 ± 1.96·0.053619 = (-0.05509, 0.15509)
        r = sc.therapy_from_counts(20, 100, 15, 100)
        assert r["arr"]["value"] == pytest.approx(0.05)
        assert r["arr"]["ci_low"] == pytest.approx(-0.05509, abs=1e-4)
        assert r["arr"]["ci_high"] == pytest.approx(0.15509, abs=1e-4)
        # CI 跨 0 → NNT CI 跨越無限大（Altman 1998）
        assert r["nnt"]["ci_crosses_infinity"] is True
        assert "∞" in r["nnt"]["ci_text"]

    def test_odds_ratio(self):
        # a=10,b=90（試驗組）；c=20,d=80（對照組）→ OR = 10·80 / (90·20) = 0.4444
        r = sc.therapy_from_counts(20, 100, 10, 100)
        assert r["or"]["value"] == pytest.approx(800 / 1800)
        # RR = 0.10 / 0.20 = 0.5
        assert r["rr"]["value"] == pytest.approx(0.5)

    def test_zero_cell_does_not_silently_correct(self):
        r = sc.therapy_from_counts(10, 100, 0, 100)
        assert r["rr"] is None and r["or"] is None
        assert "連續性校正" in r["note"]

    def test_events_exceed_total(self):
        with pytest.raises(ValueError):
            sc.therapy_from_counts(120, 100, 10, 100)


class TestNNTConfidenceInterval:
    def test_ci_not_crossing_zero(self):
        # ARR 0.05 (0.02–0.08) → NNT 20，CI 1/0.08 = 12.5 到 1/0.02 = 50
        n = sc.nnt_from_arr(0.05, 0.02, 0.08)
        assert n.ci_low == pytest.approx(12.5)
        assert n.ci_high == pytest.approx(50)
        assert n.ci_crosses_infinity is False


class TestWilson:
    def test_newcombe_1998_example(self):
        # Newcombe RG. Stat Med 1998;17:857-72，例 81/263：Wilson 0.2553–0.3662
        lo, hi = sc.wilson_ci(81, 263)
        assert lo == pytest.approx(0.2553, abs=5e-4)
        assert hi == pytest.approx(0.3662, abs=5e-4)


class TestDiagnostic:
    def test_ferritin_textbook_example(self):
        # Straus et al., Evidence-Based Medicine（serum ferritin ≤65 mmol/L 診斷缺鐵性貧血）
        # TP 731, FP 270, FN 78, TN 1500 → Sens 90%, Spec 85%, LR+ ≈ 6, LR− ≈ 0.11
        r = sc.diagnostic(731, 270, 78, 1500)
        assert r["sensitivity"]["value"] == pytest.approx(0.90, abs=0.005)
        assert r["specificity"]["value"] == pytest.approx(0.85, abs=0.005)
        assert r["lr_positive"]["value"] == pytest.approx(6, abs=0.1)
        assert r["lr_negative"]["value"] == pytest.approx(0.11, abs=0.01)

    def test_lr_undefined_when_no_false_positive(self):
        r = sc.diagnostic(50, 0, 5, 45)
        assert r["lr_positive"] is None


class TestPostTest:
    def test_fagan(self):
        # 事前 20% → odds 0.25；× LR 10 → odds 2.5 → 機率 2.5/3.5 = 0.7143
        r = sc.post_test_probability(0.20, 10)
        assert r["posttest_probability"] == pytest.approx(2.5 / 3.5)

    def test_lr_one_is_uninformative(self):
        assert sc.post_test_probability(0.3, 1)["posttest_probability"] == pytest.approx(0.3)

    def test_pretest_must_be_open_interval(self):
        with pytest.raises(ValueError):
            sc.post_test_probability(1.0, 2)


class TestBaseline:
    def test_individualised_nnt(self):
        # 病人基線 10%，RR 0.75 → 治療後 7.5%，ARR 0.025，NNT = 40
        r = sc.apply_to_baseline(0.10, 0.75)
        assert r["risk_treated"] == pytest.approx(0.075)
        assert r["arr"] == pytest.approx(0.025)
        assert r["nnt"]["value"] == 40
        assert r["per_100"] == {"untreated": 10.0, "treated": 7.5}


class TestCLI:
    def test_cli_json(self, capsys):
        assert sc.main(["therapy", "--cer", "0.2", "--eer", "0.15"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["tool"] == "stats_calc"
        assert out["result"]["nnt"]["value"] == 20

    def test_cli_bad_value_exit_1(self, capsys):
        assert sc.main(["posttest", "--pretest", "0", "--lr", "2"]) == 1
        assert "pretest" in capsys.readouterr().err
