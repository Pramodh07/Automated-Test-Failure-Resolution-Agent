# ADR 0002 — Python owns orchestration; the LLM is bounded

- **Status:** Accepted
- **Date:** 2026-12-05
- **Context:** An LLM can summarize evidence and propose changes, but it cannot
  be trusted to enforce state, budgets, authorization or financial controls.
  Model output is untrusted and may be manipulated by prompt injection.
- **Decision:** Implement the workflow as an explicit Python state machine.
  Every transition is validated against a fixed transition table, every tool
  call is authorized server-side against an allowlist, and every model response
  is parsed into a strict Pydantic schema. Model calls are optional inputs to a
  deterministic process, never the process controller.
- **Consequences:** Some flexibility is lost (the model cannot invent tools or
  states), but behavior is reproducible, testable and auditable. Invalid or
  low-confidence output results in `UNKNOWN` and human escalation rather than a
  guessed fix.
- **Alternatives rejected:** Letting the LLM choose transitions or tools
  directly; parsing free-form prose for security decisions; retry loops that
  keep editing a patch until tests pass.
