"""Explicit protocol-valid responses for controlled CLI substitutes only."""

import json
import re
from typing import Any


def review_payload(prompt: str, payload: dict[str, Any]) -> str:
    verdict = payload.get("verdict", "")
    if verdict not in {"APPROVE", "REJECT", "REVISE", "NEEDS_REVIEW"}:
        return json.dumps(payload)
    if "Phase: BLIND" in prompt:
        match = re.search(r"Requirements: (.*)", prompt)
        assert match
        targets = json.loads(match.group(1))
        materials = prompt.split("Permitted Source Materials:\n", 1)[1].split("Instructions:", 1)[0]
        quotes = [
            line for line in materials.splitlines() if line.strip() and not line.startswith("---")
        ]
        citations = quotes[:1]
    else:
        claims_text = prompt.split("Candidate Proposed Claims to Review:\n", 1)[1]
        claims, _ = json.JSONDecoder().raw_decode(claims_text)
        targets = [claim["claim_id"] for claim in claims]
        materials = prompt.split("Permitted Source Materials:\n", 1)[1].split(
            "Candidate Proposed Claims", 1
        )[0]
        citations = [
            line for line in materials.splitlines() if line.strip() and not line.startswith("---")
        ][:1]
    return json.dumps(
        {
            **payload,
            "items": [
                {
                    "target_id": target,
                    "verdict": verdict,
                    "rule_id": "RULE-SEMANTIC-TEST",
                    "reason": payload.get("reason", "Controlled review of supplied materials."),
                    "citations": citations if verdict == "APPROVE" else [],
                }
                for target in targets
            ],
        }
    )


def continuity_answer_payload(prompt: str) -> str:
    """Return a protocol-valid controlled answer for continuity tests only."""
    question_text = prompt.split("Questions:\n", 1)[1].split(
        "\n\nCurrent committed canonical claims:", 1
    )[0]
    questions = json.loads(question_text)
    entries_text = prompt.split("Current committed canonical claims:\n", 1)[1].split(
        "\n\nDeduplicated citation source-context index:", 1
    )[0]
    entries = json.loads(entries_text)
    selected_entry = next(
        (entry for entry in entries if entry.get("citations")),
        None,
    )
    answers = []
    for question in questions:
        selected_claims = (
            [{"claim_id": selected_entry["claim_id"], "citation_indexes": [0]}]
            if selected_entry is not None
            else []
        )
        answers.append(
            {
                "question_id": question["question_id"],
                "answer": "Controlled continuity answer from the committed ledger.",
                "selected_claims": selected_claims,
                "reason": "Controlled protocol fixture.",
            }
        )
    return json.dumps({"answers": answers})


def continuity_score_payload(prompt: str) -> str:
    """Return a complete, protocol-valid controlled continuity score."""
    items_text = prompt.split(
        "Questions, actual answers, source chains, and isolated scoring labels:\n", 1
    )[1].split("\n\nPermitted source documents:", 1)[0]
    items = json.loads(items_text)
    judgments = []
    for item in items:
        judgments.append(
            {
                "question_id": item["question_id"],
                "status": "SUPPORTED",
                "fact_judgments": [
                    {
                        "fact_id": f"fact-{index + 1:03d}",
                        "status": "SUPPORTED",
                        "evidence": "Controlled source-backed fixture evidence.",
                        "reason": "Controlled protocol fixture.",
                    }
                    for index, _fact in enumerate(item["expected_facts"])
                ],
                "temporal_status": "VERIFIED",
                "state_status": "NOT_APPLICABLE",
                "evidence": "Controlled source-backed fixture evidence.",
                "reason": "Controlled protocol fixture.",
            }
        )
    return json.dumps({"verdict": "PASS", "judgments": judgments})
