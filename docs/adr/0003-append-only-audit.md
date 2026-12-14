# ADR 0003 — Append-only, hash-chained audit events

- **Status:** Accepted
- **Date:** 2026-12-05
- **Context:** Banking and insurance workflows require non-repudiation,
  traceability and tamper detection. The agent performs actions that must be
  attributable to a service, model version, tool call, patch and human
  reviewer.
- **Decision:** Persist audit events in an append-only table with
  `previous_event_hash` and `event_hash` columns forming a hash chain. Enforce
  append-only at the database layer with a trigger that rejects `UPDATE` and
  `DELETE`. Export required events to the enterprise SIEM and define retention
  and legal-hold behavior with compliance stakeholders.
- **Consequences:** Corrections are recorded as new compensating events, never
  in-place edits. The hash chain makes unauthorized modification detectable but
  is not a substitute for protected storage, least-privilege grants, backups or
  SIEM review. Execution purges set `execution_id` to `NULL` rather than
  deleting audit history.
- **Alternatives rejected:** Mutable audit rows (weak non-repudiation); relying
  on application discipline alone (no defence in depth); storing raw prompts or
  customer data in audit metadata (unnecessary sensitive-data exposure).
