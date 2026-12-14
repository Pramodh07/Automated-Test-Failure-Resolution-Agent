# ADR 0004 — HMAC-signed ingestion and a PostgreSQL transactional outbox

- **Status:** Accepted
- **Date:** 2026-12-05
- **Context:** CI must hand failed-test events to the service over an untrusted
  network. The service must reject forged or replayed requests, never lose an
  accepted event when a process crashes, and remain auditable. Regulated
  environments also constrain which brokers and libraries may be introduced;
  every new infrastructure dependency needs review.
- **Decision:**
  1. Authenticate with HMAC-SHA256 over `<timestamp>.<raw body>` using
     `X-CI-Timestamp` and `X-CI-Signature: sha256=<hex>`. Reject timestamps
     outside a configurable window. An empty secret fails closed with 503.
  2. Accept events only for exact-match allowlisted repositories and branches
     (branch entries may end in `/*` to allow a namespace); an empty allowlist
     denies everything.
  3. Persist the execution, normalized event, content hash, genesis audit row
     and first queue job in one PostgreSQL transaction.
  4. Use the `queue_jobs` table as the durable queue. Workers claim with
     `FOR UPDATE SKIP LOCKED`, hold a lease, and treat the attempt counter as a
     fencing token so a worker whose lease expired cannot complete or fail a
     job that another worker reclaimed.
  5. Deduplicate on `event_id`. A repeat with identical content returns the
     existing execution; a repeat with different content is `409 Conflict` and
     is never silently merged.
- **Consequences:** The webhook path stays short and has no LLM, Git or artifact
  calls; it returns `202` as soon as the outbox row commits. Retries use
  exponential backoff and dead-letter after a bounded attempt budget, with an
  audit record and a terminal `FAILED` transition where the state machine
  permits it. PostgreSQL becomes a hard dependency for both API and worker, and
  queue throughput is bounded by database capacity. That is acceptable at the
  expected volume and keeps the audit trail in one transactional store.
- **Alternatives rejected:** Direct in-memory `asyncio` queues or background
  tasks (lost on restart); broker-first designs requiring SQS/RabbitMQ/Kafka
  approval before the workflow exists (deferred behind `QUEUE_BACKEND`, which
  currently fails closed for anything but `local`); accepting unsigned webhooks
  behind a network ACL alone (no defence in depth); deduplicating on payload
  equality instead of `event_id` (replay ambiguity).
