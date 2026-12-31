"""Drafts, the deterministic verifier and the response letter. No I/O and no LLM here."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

Decision = Literal["contest", "accept", "need_info"]

# A contest without at least one of these records is not worth sending.
CORE_EVIDENCE: dict[str, set[str]] = {
    "fraud": {"authentication"},
    "not_received": {"delivery"},
    "not_as_described": {"listing"},
    "credit_not_processed": {"refund"},
    "duplicate": {"related_order"},
    "subscription_cancelled": {"subscription"},
}


class Claim(BaseModel):
    text: str = Field(description="One factual sentence. Dates as YYYY-MM-DD, amounts as 12.34")
    evidence_ids: list[str] = Field(description="Ids of the records that prove this sentence")


class Draft(BaseModel):
    decision: Decision = Field(
        description="contest: the evidence defeats the claim. accept: the cardholder is right or"
        " the evidence cannot win. need_info: one obtainable record would settle it"
    )
    rationale: str = Field(description="Two or three sentences for the internal reviewer")
    claims: list[Claim] = Field(description="Facts for the response. Empty unless contesting")
    policy_ids: list[str] = Field(description="Ids of the playbook sections that were applied")
    missing: list[str] = Field(description="Records to obtain. Empty unless need_info")


class Issue(BaseModel):
    code: str
    message: str


# Values that are easy to get wrong and easy to check: dates, amounts, reference numbers.
_DOCUMENT_PROVES = {"proof_of_delivery": "delivery", "refund_confirmation": "refund"}
_CHECKABLE = re.compile(
    r"\d{4}-\d{2}-\d{2}|\d[\d,]*\.\d{2}(?!\d)|\b(?=[A-Z0-9-]*\d)[A-Z][A-Z0-9-]{5,}\b"
)


def _proves(record: dict[str, Any]) -> str:
    """The kind of fact a record can prove. An uploaded document can stand in for a system record."""
    if record["kind"] == "document":
        return _DOCUMENT_PROVES.get(record.get("document_type", ""), "document")
    return str(record["kind"])


def verify(
    dispute: dict[str, Any],
    draft: Draft,
    evidence: dict[str, dict[str, Any]],
    policies: dict[str, Any],
) -> list[Issue]:
    """Find every statement in the draft that the collected records do not support."""
    issues: list[Issue] = []
    reason = dispute["reason"]
    known_facts = set(_CHECKABLE.findall(json.dumps(dispute, default=str)))

    def add(code: str, message: str) -> None:
        issues.append(Issue(code=code, message=message))

    for source in draft.policy_ids:
        if source not in policies:
            add("unknown_policy", f"policy {source!r} was not retrieved")
    if not draft.policy_ids:
        add("no_policy", "name the playbook section that was applied")

    cited_kinds = set()
    for number, claim in enumerate(draft.claims, 1):
        known = [e for e in claim.evidence_ids if e in evidence]
        for source in claim.evidence_ids:
            if source not in evidence:
                add("unknown_evidence", f"claim {number} cites {source!r}, which was not retrieved")
        if not claim.evidence_ids:
            add("no_evidence", f"claim {number} cites no evidence")
        cited_kinds |= {_proves(evidence[e]) for e in known}
        for source in known:
            if evidence[source].get("matches_order") is False:
                add("other_order", f"claim {number} uses {source!r}, which is for another order")
        # Compare whole tokens, so 9.00 is not "found" inside 129.00.
        proven = known_facts | set(_CHECKABLE.findall(json.dumps([evidence[e] for e in known])))
        for value in _CHECKABLE.findall(claim.text):
            if value.replace(",", "") not in proven and value not in proven:
                add("unsupported_value", f"claim {number} says {value}, not found in its evidence")

    if draft.decision == "contest":
        if not draft.claims:
            add("no_claims", "a contest needs at least one claim")
        if not cited_kinds & CORE_EVIDENCE[reason]:
            wanted = ", ".join(sorted(CORE_EVIDENCE[reason]))
            add("missing_core_evidence", f"contesting {reason!r} needs evidence of kind: {wanted}")
    elif draft.claims:
        add("unexpected_claims", "claims are only for a contest: use rationale instead")
    if draft.decision == "need_info" and not draft.missing:
        add("nothing_missing", "need_info must say which record is missing")
    return issues


def render_letter(dispute: dict[str, Any], draft: Draft) -> str:
    """Build the letter from verified claims, so no unchecked model text reaches the network."""
    head = (
        f"Dispute {dispute['id']}, order {dispute['order_id']}, "
        f"{dispute['amount']} {dispute['currency']}\n\n"
    )
    if draft.decision == "need_info":
        return f"{head}No response yet. More evidence is needed before this can be answered."
    if draft.decision == "accept":
        return f"{head}The merchant accepts this dispute."
    lines = [f"{n}. {c.text} [{', '.join(c.evidence_ids)}]" for n, c in enumerate(draft.claims, 1)]
    return f"{head}The merchant contests this dispute for these reasons:\n\n" + "\n".join(lines)
