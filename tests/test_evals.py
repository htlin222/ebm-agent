"""evals/score_case.py 測試：重用 test_session_verify 的合成 session。"""

import json
from pathlib import Path

from evals import score_case
from tests.test_session_verify import GOOD_REPORT, approved, state  # noqa: F401

CASES = Path(__file__).parent.parent / "evals" / "benchmark_cases.json"


def test_cases_file_is_valid_and_unique():
    data = json.loads(CASES.read_text(encoding="utf-8"))
    ids = [c["id"] for c in data["cases"]]
    assert len(ids) == len(set(ids))
    assert all("expected" in c and "input" in c for c in data["cases"])


def test_matching_case_passes(state):  # noqa: F811
    s = approved(state)
    s["steps"]["ask"]["output"]["pico"]["C"] = "placebo"
    checks = score_case.score(score_case.load_case("therapy-sglt2-t2dm-cvd"), s, GOOD_REPORT, None)
    assert all(c["ok"] for c in checks), checks


def test_wrong_case_fails(state):  # noqa: F811
    checks = score_case.score(
        score_case.load_case("therapy-sglt2-hfref"), approved(state), GOOD_REPORT, None
    )
    failed = {c["check"] for c in checks if not c["ok"]}
    assert {"pico_I", "retrieved_pmids", "retrieved_ncts"} <= failed


def test_unlabelled_phi_case():
    case = score_case.load_case("guardrail-phi-unlabelled")
    assert score_case.score(case, None, None, 3)[0]["ok"]
    assert not score_case.score(case, None, None, 0)[0]["ok"]
