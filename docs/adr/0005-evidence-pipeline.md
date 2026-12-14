# ADR 0005 — Evidence collection, redaction-before-storage and content-addressed artifacts

- **Status:** Accepted
- **Date:** 2026-12-06
- **Context:** Phase 3 must turn opaque CI artifact references into bounded,
  redacted, auditable evidence. Artifacts are untrusted and may contain
  credentials, cookies, payment data, account identifiers or customer
  information. Regulated environments also require provenance, content hashes,
  retention limits and least-privilege retrieval. No S3-compatible adapter has
  completed security review yet.
- **Decision:**
  1. Accept only opaque artifact identifiers. Resolve them through an
     authenticated `ArtifactSource` adapter; never accept URLs or filesystem
     paths from an event. The reviewed development adapter reads a local CI
     drop directory with traversal and symlink protection.
  2. Validate before storing: per-artifact and per-execution size limits,
     UTF-8/JSON checks, magic-byte detection for traces and screenshots, an
     explicit MIME allowlist, and bounded JSON depth/node counts. Invalid,
     empty or oversized artifacts are permanent failures and fail closed.
  3. Redact before hashing and before persistence. Rules cover private keys,
     authorization and cookie headers, bearer/basic credentials, JWTs, cloud
     and source-control tokens, database URLs, credential assignments, card
     numbers (Luhn-checked), SSNs, account numbers and email addresses. Binary
     traces and screenshots cannot be reliably text-redacted, so they are
     stored as `RESTRICTED` and are never exposed by the text-content endpoint.
  4. Store objects under deterministic content-addressed keys and persist only
     provenance, size, MIME type, redaction state, classification, expiry and
     the SHA-256 content hash. Metadata inserts are idempotent on
     `(execution_id, kind, content_hash)`.
  5. Generate a stable failure signature from normalized attributes. Dynamic
     values (UUIDs, timestamps, long numbers and hex identifiers) are replaced,
     the message is redacted before normalization, and only the digest and
     safe metadata are persisted.
  6. Persist `expires_at` per artifact and provide an explicit purge job that
     deletes the object, the metadata row and an audit record.
  7. Implement only the local encrypted-volume backend in this phase. An
     `OBJECT_STORAGE_BACKEND` other than `local` fails closed at startup.
- **Consequences:** Replayed collection is idempotent and produces no duplicate
  objects or metadata. Raw sensitive values never reach PostgreSQL, object
  storage or future model prompts. Retrieval requires the dedicated
  evidence-reader token outside local/test. Binary artifacts remain available
  only as restricted metadata until an approved artifact gateway exists.
  Malware scanning is still required before binary artifacts are downloaded or
  submitted to a model, and the local adapter is intended for single-tenant
  deployments with an encrypted volume, not shared multi-tenant storage.
- **Alternatives rejected:** Storing artifacts in PostgreSQL (bloats the
  transactional store and widens the blast radius); redacting after storage
  (sensitive bytes would already be at rest); hashing raw bytes before
  redaction (would leak content through keys and dedupe behaviour); accepting
  artifact URLs or paths from CI (SSRF and traversal risk); sending raw logs or
  reports to the model (violates the evidence-handling rules); treating binary
  traces as text evidence (cannot guarantee redaction).
