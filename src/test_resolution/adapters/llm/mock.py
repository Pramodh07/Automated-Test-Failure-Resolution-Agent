"""Deterministic mock provider for local development and tests.

The mock never pretends to diagnose a failure: it returns a schema-valid
``unknown`` assessment and requires human investigation. That keeps local
workflows safe and makes the mock's output predictable.
"""

from __future__ import annotations

import json

from test_resolution.ports.llm import LlmRequest, LlmResponse


class DeterministicMockProvider:
    """Return a fixed, safe classification for any request."""

    async def complete(self, request: LlmRequest) -> LlmResponse:
        evidence = [
            {
                "evidence_id": evidence_id,
                "reason": "available for human review",
            }
            for evidence_id in request.evidence_ids[:5]
        ]
        payload = {
            "category": "unknown",
            "summary": (
                "The deterministic mock provider cannot determine a root cause "
                "and requires human investigation."
            ),
            "confidence": 0.0,
            "evidence": evidence,
            "alternative_hypotheses": [],
            "recommended_next_action": "Escalate the failure to a human investigator.",
            "requires_human_investigation": True,
        }
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return LlmResponse(
            text=text,
            model=request.model,
            prompt_tokens=max(len(request.user_prompt) // 4, 0),
            completion_tokens=max(len(text) // 4, 0),
        )
