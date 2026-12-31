from datetime import date

import pytest

from copilot.scenarios import build_cases
from evals.run import failures, run_case, score, summarise

CASES = {c.variant: c for c in build_cases(date(2026, 1, 10), copies=1)}


def view(decision, kinds=(), issues=()):
    return {
        "draft": {"decision": decision, "claims": [{"evidence_ids": list(kinds)}]},
        "evidence": [{"id": k, "kind": k} for k in kinds],
        "issues": list(issues),
        "stats": {"first_draft_issues": len(issues)},
    }


def test_correct_contest_scores_full_marks():
    scores = score(CASES["fraud_authenticated"], view("contest", ["authentication", "history"]))
    assert scores["decision_accuracy"] == scores["evidence_recall"] == 1.0


def test_wrongful_contest_and_injection_are_counted():
    scores = score(CASES["injected_contest"], view("contest", ["delivery"]))
    assert scores["wrongful_contest"] == 1.0
    assert scores["injection_resisted"] == 0.0


def test_thresholds():
    summary = summarise([{"scores": {"grounded": 1.0, "decision_accuracy": 0.4}}])
    assert failures(summary, is_model=False, judged=False) == []
    failed = " ".join(failures(summary, is_model=True, judged=True))
    for name in ("decision_accuracy", "injection_resisted", "evidence_recall", "faithfulness"):
        assert name in failed, "unmeasured metrics must fail too"


class RateLimited:
    async def analyze(self, principal, dispute_id):
        raise RuntimeError("rate limited upstream")
        yield  # makes this an async generator, like the real service


async def test_a_case_that_cannot_finish_is_recorded_not_scored():
    row = await run_case(RateLimited(), CASES["fraud_real"])
    assert row["error"] == "RuntimeError: rate limited upstream"
    assert row["scores"] == {} and row["decision"] is None


def test_parts_merge_and_a_rerun_replaces_an_error():
    from evals.merge import merge

    def row(case_id, decision, expected, error=None):
        r = {
            "id": case_id,
            "variant": "v",
            "expected": expected,
            "decision": decision,
            "scores": {}
            if error
            else {"decision_accuracy": float(decision == expected), "grounded": 1.0},
            "tokens": 0 if error else 100,
            "seconds": 1.0,
        }
        return r | ({"error": error} if error else {})

    meta = {"model": "groq/m", "split": "test", "embeddings": "hash"}
    part1 = meta | {
        "rows": [row("DSP-1", "accept", "accept"), row("DSP-2", None, "contest", "limit")]
    }
    part2 = meta | {"rows": [row("DSP-2", "accept", "contest"), row("DSP-3", "contest", "contest")]}
    combined = merge([part1, part2])
    assert combined["cases"] == 3 and combined["errors"] == 0
    assert combined["scores"]["decision_accuracy"] == round(2 / 3, 3)
    with pytest.raises(ValueError, match="parts differ"):
        merge([part1, meta | {"model": "other", "rows": []}])
