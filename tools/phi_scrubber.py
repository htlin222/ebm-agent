#!/usr/bin/env python3
"""本地端 PHI 去識別化：在任何文字送往外部 API（LLM、PubMed）之前先過這一層。

策略：規則式（regex），寧可多遮不可漏遮。參考 HIPAA Safe Harbor 18 類識別子中，
在台灣臨床文字最常見的幾類：姓名（有標籤者）、身分證／居留證號、病歷號、
精確日期（保留年份）、電話、Email、地址、>89 歲年齡。

限制（必須讓使用者知道）：無標籤的自由文字姓名（例：「王小明今天回診」）無法可靠偵測。
因此 --strict 模式下，若偵測到「疑似殘留姓名」的樣式，exit 3，要求人工確認。

CLI：
    echo "病人王小明，病歷號 A1234567，2024/03/05 入院" | phi_scrubber.py
    phi_scrubber.py --strict < note.txt

stdout：JSON {"text": 去識別化文字, "deidentified": true, "counts": {...}, "warnings": [...]}
注意：輸出 **不含** 原始值，避免 PHI 經由 log 外流。
exit code：0 成功、1 使用錯誤（空輸入）、3 strict 模式下仍有疑似殘留。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field

# 常見姓氏（涵蓋台灣人口絕大多數），用於偵測「稱謂/角色 + 姓名」樣式
_SURNAMES = (
    "陳林黃張李王吳劉蔡楊許鄭謝郭洪曾邱廖賴周徐蘇葉莊呂江何蕭羅高潘簡朱鍾彭游詹胡施沈余趙盧梁顏柯"
    "孫魏翁戴范宋方鄧杜傅侯曹溫薛丁馬蔣唐卓藍馮姚石董紀歐程連古汪湯姜田康鄒白涂尤巫韓龔嚴袁鐘黎金阮"
)
_NAME = rf"[{_SURNAMES}][一-鿿○〇Ｏ]{{1,2}}"


@dataclass
class Rule:
    label: str
    pattern: re.Pattern[str]
    replace: str | None = None  # None → 用 [LABEL]
    group: int = 0  # 只替換此 group（保留前面的標籤字樣）


def _r(p: str, flags: int = 0) -> re.Pattern[str]:
    return re.compile(p, flags)


# 順序有意義：先處理含標籤的欄位，再處理通用樣式
RULES: list[Rule] = [
    Rule("EMAIL", _r(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    # 台灣身分證／新式居留證：1 英文 + [12 或 89] + 8 數字
    Rule("NATIONAL_ID", _r(r"(?<![A-Za-z0-9])[A-Z][1289]\d{8}(?![A-Za-z0-9])")),
    # 舊式居留證：2 英文 + 8 數字
    Rule("NATIONAL_ID", _r(r"(?<![A-Za-z0-9])[A-Z][A-D]\d{8}(?![A-Za-z0-9])")),
    # 病歷號：有標籤者
    Rule(
        "MRN",
        _r(
            r"((?:病歷(?:號碼?|編號)|病歷號|MRN|Chart\s*No\.?|Medical\s+record\s+(?:no\.?|number))"
            r"\s*[:：#]?\s*)([A-Za-z]?\d[\dA-Za-z-]{3,})",
            re.I,
        ),
        group=2,
    ),
    # 姓名：有標籤者
    Rule(
        "NAME",
        _r(
            r"((?:姓名|病人姓名|患者姓名|Name|Patient)\s*[:：]\s*)"
            rf"({_NAME}|[A-Z][a-z]+(?:\s+[A-Z][a-z]+){{1,2}})"
        ),
        group=2,
    ),
    # 姓名：角色稱謂 + 姓名（病人王小明、家屬陳○○）
    Rule("NAME", _r(rf"((?:病人|患者|病患|個案|家屬|案主|案母|案父|配偶)\s*)({_NAME})"), group=2),
    # 姓名：姓名 + 先生/小姐/女士/太太/阿嬤...
    Rule("NAME", _r(rf"({_NAME})(?=\s*(?:先生|小姐|女士|太太|阿伯|阿嬤|阿公|伯伯|阿姨))"), group=1),
    # 電話：手機、市話
    Rule("PHONE", _r(r"(?<!\d)09\d{2}[-\s]?\d{3}[-\s]?\d{3}(?!\d)")),
    Rule("PHONE", _r(r"(?<!\d)\(?0[2-8]\)?[-\s]?\d{3,4}[-\s]?\d{4}(?!\d)")),
    # 地址：縣市 + 路/街 + 號
    Rule(
        "ADDRESS",
        _r(
            r"[一-鿿]{1,4}[縣市][一-鿿0-9]{0,12}?(?:路|街|大道)"
            r"[一-鿿0-9段巷弄之-]{0,15}號(?:[0-9之-]*樓)?"
        ),
    ),
]

# 日期：保留年份（Safe Harbor 允許），其餘遮蔽
_DATE_RULES: list[tuple[re.Pattern[str], str]] = [
    # 西元 2024/03/05、2024-3-5、2024.03.05
    (_r(r"(?<!\d)((?:19|20)\d{2})[/\-.](0?[1-9]|1[0-2])[/\-.](0?[1-9]|[12]\d|3[01])(?!\d)"), "ad"),
    # 2024年3月5日
    (
        _r(r"(?<!\d)((?:19|20)\d{2})\s*年\s*(0?[1-9]|1[0-2])\s*月\s*(0?[1-9]|[12]\d|3[01])\s*日"),
        "ad",
    ),
    # 民國 113/03/05、113年3月5日（民國年 + 1911）
    (
        _r(
            r"(?<!\d)(?:民國\s*)?(1[0-2]\d|[89]\d)[/\-.](0?[1-9]|1[0-2])[/\-.](0?[1-9]|[12]\d|3[01])(?!\d)"
        ),
        "roc",
    ),
    (
        _r(
            r"(?:民國\s*)?(?<!\d)(1[0-2]\d|[89]\d)\s*年\s*(0?[1-9]|1[0-2])\s*月\s*(0?[1-9]|[12]\d|3[01])\s*日"
        ),
        "roc",
    ),
    # 03/05/2024（美式）
    (_r(r"(?<!\d)(0?[1-9]|1[0-2])/(0?[1-9]|[12]\d|3[01])/((?:19|20)\d{2})(?!\d)"), "us"),
]

# 年齡 > 89 → 90+（Safe Harbor）
_AGE = _r(r"(?<!\d)(9\d|1[0-2]\d)\s*(歲|y/o|yo|year-old|years old|-year-old)", re.I)

# strict 模式：疑似殘留的姓名樣式（姓氏 + 1~2 字，後接常見臨床動詞）
_RESIDUAL_NAME = _r(rf"{_NAME}(?=(?:今天|今日|於|因|主訴|自述|表示|回診|入院|出院|住院))")


@dataclass
class ScrubResult:
    text: str
    counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "tool": "phi_scrubber",
            "deidentified": True,
            "text": self.text,
            "counts": self.counts,
            "warnings": self.warnings,
        }


def _bump(counts: dict[str, int], label: str, n: int = 1) -> None:
    if n:
        counts[label] = counts.get(label, 0) + n


def scrub(text: str) -> ScrubResult:
    counts: dict[str, int] = {}

    for kind_pattern, kind in _DATE_RULES:

        def _date_sub(m: re.Match[str], kind: str = kind) -> str:
            if kind == "ad":
                year = m.group(1)
            elif kind == "roc":
                year = str(int(m.group(1)) + 1911)
            else:
                year = m.group(3)
            return f"[DATE:{year}]"

        text, n = kind_pattern.subn(_date_sub, text)
        _bump(counts, "DATE", n)

    for rule in RULES:
        token = rule.replace or f"[{rule.label}]"
        if rule.group:

            def _grp(m: re.Match[str], g: int = rule.group, token: str = token) -> str:
                s, e = m.span(g)
                ms = m.start()
                whole = m.group(0)
                return whole[: s - ms] + token + whole[e - ms :]

            text, n = rule.pattern.subn(_grp, text)
        else:
            text, n = rule.pattern.subn(token, text)
        _bump(counts, rule.label, n)

    text, n = _AGE.subn(lambda m: f"90+ {m.group(2)}", text)
    _bump(counts, "AGE_OVER_89", n)

    warnings = []
    residual = _RESIDUAL_NAME.findall(text)
    if residual:
        warnings.append(
            f"偵測到 {len(residual)} 處疑似未標籤姓名（姓氏 + 1~2 字 + 臨床動詞），請人工確認。"
        )
    warnings.append("規則式去識別化無法保證偵測所有無標籤姓名與罕見識別子，送出前請人工檢視。")
    return ScrubResult(text=text, counts=counts, warnings=warnings)


def has_residual_risk(result: ScrubResult) -> bool:
    return bool(_RESIDUAL_NAME.search(result.text))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="phi_scrubber", description="本地端 PHI 去識別化")
    ap.add_argument("--strict", action="store_true", help="仍有疑似殘留時 exit 3")
    ap.add_argument(
        "--text-only", action="store_true", help="stdout 只輸出去識別化文字（方便 pipe）"
    )
    args = ap.parse_args(argv)

    raw = sys.stdin.read()
    if not raw.strip():
        print("phi_scrubber: stdin 為空", file=sys.stderr)
        return 1
    result = scrub(raw)
    print(f"phi_scrubber: {json.dumps(result.counts, ensure_ascii=False)}", file=sys.stderr)

    if args.text_only:
        sys.stdout.write(result.text)
    else:
        json.dump(result.to_json(), sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")

    if args.strict and has_residual_risk(result):
        print("phi_scrubber: strict 模式攔截——疑似殘留姓名，請人工處理後重跑", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
