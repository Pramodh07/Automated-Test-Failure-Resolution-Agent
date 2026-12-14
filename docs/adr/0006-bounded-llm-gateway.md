# ADR 0006 — Bounded LLM gateway and evidence-grounded classification

- **Status:** Accepted
- **Date:** 2026-12-07
- **Context:** Phase 4 introduces a model call into a regulated workflow. The
  model must help classify failures without becoming an authority over state,
  without receiving secrets or customer data, without unbounded spend, and
  without turning a provider outage or a malformed response into a corrupted
  workflow. Only one provider adapter has completed review; a second provider
  and automated prompt evaluation are not yet approved.
- **Decision:**
  1. Keep the provider interface thin: one `complete` call that accepts a
     system prompt, user prompt, model and output limit, and returns text plus
     token usage. All policy lives in the gateway, not the adapter.
  2. Implement exactly two providers: a deterministic `mock` that always
     returns an `unknown` assessment requiring human review, and one
     OpenAI-compatible HTTP adapter. `LLM_PROVIDER=azure_openai` fails closed at
     startup until its adapter and access controls are reviewed.
  3. Put redaction, prompt/response size ceilings, a sliding-window request
     rate limit, a per-attempt timeout, bounded retries with backoff, and
     per-execution call/cost budgets in the gateway. Budgets are reserved
     atomically in PostgreSQL before each attempt so restarts cannot overspend.
  4. Version prompts (`classification.v1`) and delimit evidence and event text
     as untrusted data. The schema and the prompt instruct the model to ignore
     instructions inside evidence.
  5. Require model output to match `RootCauseAssessment`. Reject any citation of
     an evidence ID that does not belong to the execution. Redact model-authored
     strings before persistence.
  6. Route by deterministic policy. Only non-security, non-unknown, cited,
     confident assessments that do not request human investigation proceed to
     `INVESTIGATING`. Everything else escalates to `NEEDS_HUMAN_REVIEW`.
  7. Treat provider outage, malformed output, budget exhaustion and invalid
     citations as inconclusive classification, not execution failure. Audit a
     non-sensitive record and let the job complete after bounded retries.
  8. Never log or audit prompt or response text. Persist only hashes, token
     counts, cost, model, prompt version and evidence IDs.
- **Consequences:** The model is a bounded decision-support component; Python
  still owns every state transition. Spend and failure modes are bounded and
  auditable. Classification quality depends on evidence availability, so the
  safe default is human review. The gateway adds one call budget to the
  execution row, which is a small, non-sensitive counter. The mock provider
  keeps tests and local runs deterministic.
- **Alternatives rejected:** Letting the adapter own retries or budgets (splits
  policy across adapters and makes accounting inconsistent); trusting the model
  to self-report confidence and citations without validation (hallucinated
  evidence would corrupt audit); failing the execution on provider outage
  (loses accepted work and misstates the failure cause); sending raw evidence to
  the model (violates the evidence-handling rules); implementing Azure OpenAI
  speculatively (unreviewed adapter and credentials path); storing prompt or
  response text in audit (retains sensitive data and defeats redaction).
