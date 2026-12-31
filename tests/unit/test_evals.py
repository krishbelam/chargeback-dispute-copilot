from datetime import date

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
