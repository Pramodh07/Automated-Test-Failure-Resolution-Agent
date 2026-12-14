"""Deterministic LLM provider doubles for unit and worker tests."""

from __future__ import annotations

import json
from collections.abc import Sequence

from test_resolution.ports.llm import LlmRequest, LlmResponse


def classification_json(
    *,
    category: str = "application_bug",
    evidence_ids: Sequence[str] = (),
    confidence: float = 0.9,
    requires_human_investigation: bool = False,
) -> str:
    """Build a schema-valid assessment payload."""

    evidence = [
        {"evidence_id": evidence_id, "reason": "supports the classification"}
        for evidence_id in evidence_ids
    ]
    if category == "unknown":
        requires_human_investigation = True
    if category == "security_related":
        requires_human_investigation = True
    return json.dumps(
        {
            "category": category,
            "summary": "A deterministic test classification grounded in the supplied evidence.",
            "confidence": confidence,
            "evidence": evidence,
            "alternative_hypotheses": [],
            "recommended_next_action": "Continue with the approved investigation workflow.",
            "requires_human_investigation": requires_human_investigation,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


class FakeLlmProvider:
    """Provider double that records requests and returns queued responses."""

    def __init__(
        self,
        responses: Sequence[str | BaseException] | None = None,
        *,
        category: str = "application_bug",
        confidence: float = 0.9,
        requires_human_investigation: bool = False,
        cite_evidence: bool = True,
    ) -> None:
        self.requests: list[LlmRequest] = []
        self._responses = list(responses) if responses is not None else None
        self._category = category
        self._confidence = confidence
        self._requires_human_investigation = requires_human_investigation
        self._cite_evidence = cite_evidence

    def push(self, response: str | BaseException) -> None:
        if self._responses is None:
            self._responses = []
        self._responses.append(response)

    async def complete(self, request: LlmRequest) -> LlmResponse:
        self.requests.append(request)
        if self._responses is not None:
            if not self._responses:
                msg = "FakeLlmProvider has no queued response"
                raise AssertionError(msg)
            response = self._responses.pop(0)
            if isinstance(response, BaseException):
                raise response
            return self._response(request, response)

        evidence_ids = request.evidence_ids[:1] if self._cite_evidence else ()
        category = self._category
        if not evidence_ids and category != "unknown":
            category = "unknown"
        return self._response(
            request,
            classification_json(
                category=category,
                evidence_ids=evidence_ids,
                confidence=self._confidence,
                requires_human_investigation=self._requires_human_investigation,
            ),
        )

    @staticmethod
    def _response(request: LlmRequest, text: str) -> LlmResponse:
        return LlmResponse(
            text=text,
            model=request.model,
            prompt_tokens=max(len(request.user_prompt) // 4, 1),
            completion_tokens=max(len(text) // 4, 1),
        )
