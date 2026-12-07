"""phi_scrubber 測試。所有病例皆為合成資料，姓名、證號、電話皆為虛構。"""

import io
import json

from tools import phi_scrubber as ps

# 合成病例（虛構）。A123456789 為內政部公開說明用的範例格式，不對應真人。
SYNTHETIC_NOTE = (
    "姓名：王小明　病歷號：12345678\n"
    "身分證 A123456789，手機 0912-345-678，Email: test.patient@example.com\n"
    "住址：台北市中正區仁愛路一段1號3樓\n"
    "2024/03/05 因胸痛入院，民國113年3月7日出院。家屬陳大華陪同。\n"
    "92歲，有高血壓病史。"
)


def test_removes_all_labelled_identifiers():
    r = ps.scrub(SYNTHETIC_NOTE)
    for leaked in (
        "王小明",
        "12345678",
        "A123456789",
        "0912-345-678",
        "test.patient@example.com",
        "仁愛路",
        "陳大華",
        "03/05",
        "3月7日",
        "92歲",
    ):
        assert leaked not in r.text, f"PHI 未遮蔽：{leaked}"


def test_keeps_clinical_content_and_year():
    r = ps.scrub(SYNTHETIC_NOTE)
    assert "胸痛" in r.text and "高血壓" in r.text
    assert "[DATE:2024]" in r.text
    assert r.text.count("[DATE:2024]") == 2  # 民國 113 年 = 西元 2024
    assert "90+ 歲" in r.text


def test_counts_without_original_values():
    out = ps.scrub(SYNTHETIC_NOTE).to_json()
    dumped = json.dumps(out, ensure_ascii=False)
    assert out["deidentified"] is True
    assert out["counts"]["NAME"] == 2
    assert out["counts"]["DATE"] == 2
    # 輸出 JSON 本身不得夾帶原始識別子
    assert "王小明" not in dumped and "A123456789" not in dumped


def test_age_under_90_kept():
    assert "65歲" in ps.scrub("65歲男性").text


def test_lab_values_not_mistaken_for_phone_or_date():
    note = "Hb 12.3 g/dL, Cr 1.2 mg/dL, BP 135/85 mmHg, HbA1c 7.2%"
    assert ps.scrub(note).text == note


def test_honorific_name():
    assert "林志明" not in ps.scrub("林志明先生主訴頭痛").text


def test_strict_mode_blocks_unlabelled_name(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("張美玲今天回診，血壓穩定"))
    assert ps.main(["--strict"]) == 3


def test_strict_mode_passes_clean_text(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("65歲男性，第二型糖尿病，HbA1c 8.1%"))
    assert ps.main(["--strict"]) == 0


def test_empty_input_exit_1(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("  "))
    assert ps.main([]) == 1
