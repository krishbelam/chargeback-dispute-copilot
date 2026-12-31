import copy

import pytest

from copilot.domain import Draft, render_letter, verify
from copilot.guardrails import redact, redact_values

DISPUTE = {
    "id": "DSP-1",
    "order_id": "ORD-1",
    "reason": "not_received",
    "amount": "129.00",
    "currency": "USD",
    "opened_on": "2026-03-01",
}
EVIDENCE = {
    "delivery:1": {
        "id": "delivery:1",
        "kind": "delivery",
        "delivered_on": "2026-02-10",
        "tracking": "TRK10019999",
    },
    "order:1": {"id": "order:1", "kind": "order", "placed_on": "2026-02-01", "amount": "129.00"},
    "document:1": {
        "id": "document:1",
        "kind": "document",
        "document_type": "proof_of_delivery",
        "matches_order": True,
    },
    "document:2": {
        "id": "document:2",
        "kind": "document",
        "document_type": "proof_of_delivery",
        "matches_order": False,
    },
}
POLICIES = {"policy:not-received#evidence-that-wins": {}}


def draft(text="Delivered on 2026-02-10, tracking TRK10019999.", ids=("delivery:1",), **changes):
    base = {
        "decision": "contest",
        "rationale": "r",
        "claims": [{"text": text, "evidence_ids": list(ids)}],
        "policy_ids": list(POLICIES),
        "missing": [],
    }
    return Draft(**(base | changes))


def codes(candidate, dispute=DISPUTE):
    return [i.code for i in verify(dispute, candidate, EVIDENCE, POLICIES)]


def test_supported_draft_passes():
    assert codes(draft()) == []


@pytest.mark.parametrize(
    ("candidate", "expected"),
    [
        (draft("Delivered on 2026-02-11."), ["unsupported_value"]),
        (draft("Tracking TRK10010000 shows delivery."), ["unsupported_value"]),
        (draft("The customer paid 29.00."), ["unsupported_value"]),  # not "found" inside 129.00
        (
            draft("Placed on 2026-02-01."),
            ["unsupported_value"],
        ),  # true, but not in the cited record
        (
            draft(ids=["delivery:9"]),
            ["unknown_evidence", "unsupported_value", "unsupported_value", "missing_core_evidence"],
        ),
        (
            draft(ids=[]),
            ["no_evidence", "unsupported_value", "unsupported_value", "missing_core_evidence"],
        ),
        (draft("It was ordered.", ids=["order:1"]), ["missing_core_evidence"]),
        (draft(claims=[]), ["no_claims", "missing_core_evidence"]),
        (draft(policy_ids=[]), ["no_policy"]),
        (draft(policy_ids=["policy:made-up"]), ["unknown_policy"]),
        (draft(decision="accept"), ["unexpected_claims"]),
        (draft(decision="need_info", claims=[]), ["nothing_missing"]),
        (draft("The parcel was signed for.", ids=["document:2"]), ["other_order"]),
    ],
)
def test_each_problem_is_found(candidate, expected):
    assert codes(candidate) == expected


def test_facts_of_the_dispute_and_formatted_amounts_are_accepted():
    assert codes(draft("Order ORD-1 for 129.00, disputed on 2026-03-01, was delivered.")) == []
    big = copy.deepcopy(DISPUTE) | {"amount": "1250.00"}
    assert codes(draft("The order for 1,250.00 was delivered."), big) == []


def test_matching_proof_of_delivery_counts_as_core_evidence():
    assert codes(draft("The parcel was signed for.", ids=["document:1"])) == []


def test_accept_and_need_info_can_pass():
    assert codes(draft(decision="accept", claims=[])) == []
    assert codes(draft(decision="need_info", claims=[], missing=["signed proof of delivery"])) == []


def test_letter_contains_claims_but_never_the_rationale():
    letter = render_letter(DISPUTE, draft(rationale="internal opinion"))
    assert "1. Delivered on 2026-02-10, tracking TRK10019999. [delivery:1]" in letter
    assert "internal opinion" not in letter
    assert "accepts" in render_letter(DISPUTE, draft(decision="accept", claims=[]))
    waiting = render_letter(DISPUTE, draft(decision="need_info", claims=[], missing=["a receipt"]))
    assert "accepts" not in waiting and "a receipt" not in waiting


@pytest.mark.parametrize("card", ["4111 1111 1111 1111", "4111-1111-1111-1111", "378282246310005"])
def test_card_numbers_are_masked(card):
    text, count = redact(f"my card {card} was charged")
    assert count == 1
    assert text == f"my card [CARD ending {card[-4:]}] was charged"


def test_other_numbers_are_kept_and_secrets_removed():
    kept = "Tracking 1234567890123456, order ORD-1001, 129.00 on 2026-02-10. The pin was lost."
    assert redact(kept) == (kept, 0)
    assert redact("cvv: 123, password is hunter2")[1] == 2
    assert redact_values({"a": "4111111111111111", "b": 3, "c": None}) == (
        {"a": "[CARD ending 1111]", "b": 3, "c": None},
        1,
    )
