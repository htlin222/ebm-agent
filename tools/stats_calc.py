#!/usr/bin/env python3
"""確定性統計計算：治療效果（ARR/RRR/NNT/RR/OR）、診斷檢定（Sens/Spec/LR）、事後機率。

設計原則：LLM 不做算術。所有衍生數字由本模組算出，並在輸出中附上公式與方法，
讓人類能審計、讓 verify_output 能比對。

CLI（stdout 輸出 JSON，stderr 輸出 log）：
    stats_calc.py therapy --cer 0.20 --eer 0.15
    stats_calc.py therapy --control-events 20 --control-total 100 \
                          --exp-events 15 --exp-total 100
    stats_calc.py diagnostic --tp 731 --fp 270 --fn 78 --tn 1500
    stats_calc.py posttest --pretest 0.2 --lr 6
    stats_calc.py baseline --baseline-risk 0.10 --rr 0.75

exit code：0 成功、1 使用錯誤（含不合法數值）。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import asdict, dataclass

Z95 = 1.959963984540054  # 標準常態 97.5 百分位


# ---------------------------------------------------------------- 基本型別


@dataclass(frozen=True)
class Estimate:
    value: float
    ci_low: float | None = None
    ci_high: float | None = None
    method: str = ""


@dataclass(frozen=True)
class NNTEstimate:
    """NNT 的 CI 需特別處理：ARR 的 CI 跨 0 時，NNT 的 CI 會跨越無限大（Altman 1998）。"""

    value: float | None  # ARR = 0 時為 None（無限大）
    label: str  # "NNT"（有益）、"NNH"（有害）、"none"（無差異）
    ci_low: float | None = None
    ci_high: float | None = None
    ci_crosses_infinity: bool = False
    ci_text: str = ""


def _check_prob(name: str, p: float, *, open_interval: bool = False) -> None:
    if math.isnan(p) or not (0.0 <= p <= 1.0):
        raise ValueError(f"{name} 必須介於 0 與 1 之間，收到 {p}")
    if open_interval and p in (0.0, 1.0):
        raise ValueError(f"{name} 不可為 0 或 1，收到 {p}")


def _check_counts(**counts: int) -> None:
    for name, n in counts.items():
        if n < 0:
            raise ValueError(f"{name} 不可為負數，收到 {n}")


# ---------------------------------------------------------------- 比例的 CI


def wilson_ci(events: int, total: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval（Newcombe 1998 method 3）。"""
    _check_counts(events=events, total=total)
    if total == 0 or events > total:
        raise ValueError(f"events/total 不合法：{events}/{total}")
    p = events / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


# ---------------------------------------------------------------- 治療效果


def nnt_from_arr(
    arr: float, arr_low: float | None = None, arr_high: float | None = None
) -> NNTEstimate:
    """ARR = CER - EER。ARR > 0 → 治療有益（NNT）；ARR < 0 → 有害（NNH）。

    NNT 一律無條件進位（例：NNT 19.2 → 20），符合 EBM 教科書慣例。
    """
    if arr == 0:
        label, value = "none", None
    elif arr > 0:
        label, value = "NNT", float(math.ceil(1 / arr - 1e-9))
    else:
        label, value = "NNH", float(math.ceil(1 / -arr - 1e-9))

    if arr_low is None or arr_high is None:
        return NNTEstimate(value=value, label=label)

    if arr_low > 0 or arr_high < 0:  # CI 不跨 0：NNT 的 CI 為兩端倒數
        a, b = sorted((1 / abs(arr_low), 1 / abs(arr_high)))
        return NNTEstimate(
            value=value,
            label=label,
            ci_low=a,
            ci_high=b,
            ci_text=f"{label} 95% CI {a:.1f} to {b:.1f}",
        )

    # CI 跨 0：Altman 1998 表示法 —— NNTB x 到 ∞ 到 NNTH y
    parts = []
    if arr_high > 0:
        parts.append(f"NNTB {1 / arr_high:.1f}")
    parts.append("∞")
    if arr_low < 0:
        parts.append(f"NNTH {1 / -arr_low:.1f}")
    return NNTEstimate(
        value=value,
        label=label,
        ci_crosses_infinity=True,
        ci_text="95% CI " + " to ".join(parts),
    )


def therapy_from_rates(cer: float, eer: float) -> dict:
    """只有事件率（無樣本數）時：點估計，不給 CI。"""
    _check_prob("CER", cer)
    _check_prob("EER", eer)
    arr = cer - eer
    out: dict = {
        "input": {"cer": cer, "eer": eer},
        "arr": asdict(Estimate(arr, method="CER - EER")),
        "nnt": asdict(nnt_from_arr(arr)),
        "note": "僅有事件率，未提供樣本數，無法計算信賴區間。",
    }
    if cer > 0:
        out["rr"] = asdict(Estimate(eer / cer, method="EER / CER"))
        out["rrr"] = asdict(Estimate(arr / cer, method="(CER - EER) / CER"))
    return out


def therapy_from_counts(
    control_events: int, control_total: int, exp_events: int, exp_total: int
) -> dict:
    """2x2 表：事件數／總數。CI：ARR 用 Wald、RR/OR 用 log 法（Katz / Woolf）。"""
    _check_counts(
        control_events=control_events,
        control_total=control_total,
        exp_events=exp_events,
        exp_total=exp_total,
    )
    if control_total == 0 or exp_total == 0:
        raise ValueError("組別總數不可為 0")
    if control_events > control_total or exp_events > exp_total:
        raise ValueError("事件數不可大於總數")

    cer = control_events / control_total
    eer = exp_events / exp_total
    arr = cer - eer
    se_arr = math.sqrt(cer * (1 - cer) / control_total + eer * (1 - eer) / exp_total)
    arr_lo, arr_hi = arr - Z95 * se_arr, arr + Z95 * se_arr

    out: dict = {
        "input": {
            "control_events": control_events,
            "control_total": control_total,
            "exp_events": exp_events,
            "exp_total": exp_total,
        },
        "cer": cer,
        "eer": eer,
        "arr": asdict(Estimate(arr, arr_lo, arr_hi, "Wald: ARR ± 1.96·SE")),
        "nnt": asdict(nnt_from_arr(arr, arr_lo, arr_hi)),
    }

    if control_events > 0 and exp_events > 0:
        rr = eer / cer
        se_log_rr = math.sqrt(
            1 / exp_events - 1 / exp_total + 1 / control_events - 1 / control_total
        )
        out["rr"] = asdict(
            Estimate(
                rr,
                math.exp(math.log(rr) - Z95 * se_log_rr),
                math.exp(math.log(rr) + Z95 * se_log_rr),
                "log RR (Katz)",
            )
        )
        rrr = 1 - rr
        out["rrr"] = asdict(
            Estimate(rrr, 1 - out["rr"]["ci_high"], 1 - out["rr"]["ci_low"], "1 - RR")
        )
    else:
        out["rr"] = None
        out["rrr"] = None

    a, b = exp_events, exp_total - exp_events
    c, d = control_events, control_total - control_events
    if min(a, b, c, d) > 0:
        or_ = (a * d) / (b * c)
        se_log_or = math.sqrt(1 / a + 1 / b + 1 / c + 1 / d)
        out["or"] = asdict(
            Estimate(
                or_,
                math.exp(math.log(or_) - Z95 * se_log_or),
                math.exp(math.log(or_) + Z95 * se_log_or),
                "log OR (Woolf)",
            )
        )
    else:
        out["or"] = None

    if out["rr"] is None or out["or"] is None:
        out["note"] = "有格子為 0，未計算 RR/OR（不做連續性校正，避免隱性假設）。"
    return out


def apply_to_baseline(baseline_risk: float, rr: float) -> dict:
    """把試驗的相對效果套到「眼前病人」的基線風險上（Apply 步驟用）。

    假設相對效果在不同基線風險間恆定 —— 這是 EBM 個人化 NNT 的標準假設（Straus et al.），
    輸出中明確寫出此假設。HR 在事件率低時可近似 RR，但呼叫者須自行標註。
    """
    _check_prob("baseline_risk", baseline_risk)
    if rr <= 0 or math.isnan(rr):
        raise ValueError(f"RR 必須為正數，收到 {rr}")
    treated = baseline_risk * rr
    if treated > 1:
        raise ValueError(f"baseline_risk × RR = {treated:.3f} > 1，不合理")
    arr = baseline_risk - treated
    return {
        "input": {"baseline_risk": baseline_risk, "rr": rr},
        "risk_untreated": baseline_risk,
        "risk_treated": treated,
        "arr": arr,
        "nnt": asdict(nnt_from_arr(arr)),
        "per_100": {
            "untreated": round(baseline_risk * 100, 1),
            "treated": round(treated * 100, 1),
        },
        "assumption": "假設相對效果（RR）在不同基線風險族群間恆定。",
    }


# ---------------------------------------------------------------- 診斷檢定


def diagnostic(tp: int, fp: int, fn: int, tn: int) -> dict:
    """2x2 診斷表。比例用 Wilson CI；LR 用 log 法（Simel et al. 1991）。"""
    _check_counts(tp=tp, fp=fp, fn=fn, tn=tn)
    if tp + fn == 0 or fp + tn == 0:
        raise ValueError("疾病組與非疾病組人數皆須 > 0")

    sens = tp / (tp + fn)
    spec = tn / (fp + tn)
    out: dict = {
        "input": {"tp": tp, "fp": fp, "fn": fn, "tn": tn},
        "sensitivity": asdict(Estimate(sens, *wilson_ci(tp, tp + fn), "Wilson")),
        "specificity": asdict(Estimate(spec, *wilson_ci(tn, fp + tn), "Wilson")),
        "prevalence_in_study": (tp + fn) / (tp + fp + fn + tn),
    }
    out["ppv"] = (
        asdict(Estimate(tp / (tp + fp), *wilson_ci(tp, tp + fp), "Wilson")) if tp + fp else None
    )
    out["npv"] = (
        asdict(Estimate(tn / (tn + fn), *wilson_ci(tn, tn + fn), "Wilson")) if tn + fn else None
    )
    out["ppv_npv_note"] = "PPV/NPV 依研究盛行率而定，不可直接外推；請改用 LR + 事前機率。"

    n_dis, n_non = tp + fn, fp + tn
    if tp > 0 and fp > 0:
        lr_pos = sens / (1 - spec)
        se = math.sqrt(1 / tp - 1 / n_dis + 1 / fp - 1 / n_non)
        out["lr_positive"] = asdict(
            Estimate(
                lr_pos,
                math.exp(math.log(lr_pos) - Z95 * se),
                math.exp(math.log(lr_pos) + Z95 * se),
                "log LR",
            )
        )
    else:
        out["lr_positive"] = None
    if fn > 0 and tn > 0:
        lr_neg = (1 - sens) / spec
        se = math.sqrt(1 / fn - 1 / n_dis + 1 / tn - 1 / n_non)
        out["lr_negative"] = asdict(
            Estimate(
                lr_neg,
                math.exp(math.log(lr_neg) - Z95 * se),
                math.exp(math.log(lr_neg) + Z95 * se),
                "log LR",
            )
        )
    else:
        out["lr_negative"] = None
    return out


def post_test_probability(pretest: float, lr: float) -> dict:
    """Bayes（odds 形式）：post-odds = pre-odds × LR。"""
    _check_prob("pretest", pretest, open_interval=True)
    if lr <= 0 or math.isnan(lr):
        raise ValueError(f"LR 必須為正數，收到 {lr}")
    pre_odds = pretest / (1 - pretest)
    post_odds = pre_odds * lr
    return {
        "input": {"pretest": pretest, "lr": lr},
        "pretest_odds": pre_odds,
        "posttest_odds": post_odds,
        "posttest_probability": post_odds / (1 + post_odds),
    }


# ---------------------------------------------------------------- CLI


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="stats_calc", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("therapy", help="治療效果：ARR/RRR/NNT/RR/OR")
    t.add_argument("--cer", type=float)
    t.add_argument("--eer", type=float)
    t.add_argument("--control-events", type=int)
    t.add_argument("--control-total", type=int)
    t.add_argument("--exp-events", type=int)
    t.add_argument("--exp-total", type=int)

    d = sub.add_parser("diagnostic", help="診斷檢定：Sens/Spec/PPV/NPV/LR")
    for k in ("tp", "fp", "fn", "tn"):
        d.add_argument(f"--{k}", type=int, required=True)

    pt = sub.add_parser("posttest", help="事後機率")
    pt.add_argument("--pretest", type=float, required=True)
    pt.add_argument("--lr", type=float, required=True)

    b = sub.add_parser("baseline", help="把 RR 套到個別病人的基線風險")
    b.add_argument("--baseline-risk", type=float, required=True)
    b.add_argument("--rr", type=float, required=True)
    return p


def run(argv: list[str]) -> dict:
    args = _build_parser().parse_args(argv)
    if args.cmd == "therapy":
        counts = (args.control_events, args.control_total, args.exp_events, args.exp_total)
        if all(v is not None for v in counts):
            return therapy_from_counts(*counts)
        if args.cer is not None and args.eer is not None:
            return therapy_from_rates(args.cer, args.eer)
        raise ValueError("therapy 需要 --cer/--eer，或四個 --*-events/--*-total")
    if args.cmd == "diagnostic":
        return diagnostic(args.tp, args.fp, args.fn, args.tn)
    if args.cmd == "posttest":
        return post_test_probability(args.pretest, args.lr)
    return apply_to_baseline(args.baseline_risk, args.rr)


def main(argv: list[str] | None = None) -> int:
    try:
        result = run(sys.argv[1:] if argv is None else argv)
    except ValueError as e:
        print(f"stats_calc: {e}", file=sys.stderr)
        return 1
    json.dump({"tool": "stats_calc", "result": result}, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
