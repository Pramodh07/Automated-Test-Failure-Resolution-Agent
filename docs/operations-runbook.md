# Operations runbook

This is the first-response guide for the test failure resolution agent. It
covers the API, the durable worker, PostgreSQL, the local object store and the
observability assets. Detailed procedures live in the linked runbooks.

## 1. Service shape

| Component | What it does | Failure impact |
| --- | --- | --- |
| API (`test_resolution.main:app`) | Signed ingestion, status, evidence read, patch submission, human decisions, `/metrics` | CI cannot submit failures; reviewers cannot read evidence |
| Worker (`python -m test_resolution.workers.execution_worker`) | Claims outbox jobs and runs validate, collect, classify, investigate, patch, validate, PR stages | Work accumulates in `queue_jobs`; API stays up |
| PostgreSQL | Source of truth for executions, evidence metadata, patches, audit and queue | Total service outage; no durable work |
| Object store | Redacted evidence and reports, content-addressed | Evidence collection fails; executions escalate or fail |
| LLM provider | Classification and patch suggestions | Classification escalates to human review; execution is not failed |
| MCP tools | Read-only investigation | Investigation is inconclusive and escalates |
| Validation runner | Deterministic suites in a copied sandbox | Validation is inconclusive; no PR is created |

The API never performs LLM, Git or artifact work on the request path. A worker
outage changes latency, not correctness.

## 2. Health and first checks

```bash
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/health/ready
curl -fsS http://127.0.0.1:8000/metrics | grep agent_executions
```

- `/health/live` confirms the process serves requests.
- `/health/ready` checks the database and returns `503` when it is not usable.
  It never discloses dependency names or error text.
- `/metrics` is a private scrape endpoint. It returns `404` when metrics or
  observability are disabled.

Startup is fail-closed. If the process exits on boot, read the validation error:
it names the setting, not a secret. Common causes are a missing webhook secret,
a mock provider in staging/production, an unimplemented backend, or OTLP enabled
without a valid `https` endpoint.

## 3. Queue health

Useful signals in [`docs/observability.md`](observability.md):

- `agent_executions_total{status=...}` and current executions by state.
- `queue_depth` (if scraped) and worker job counters.
- `worker_failures_total{stage=...}`.
- Dead-letter growth, which is the primary alert.
- `llm_cost_total` against the per-execution budget.
- `patch_validation_total{status=...}` and PR publication results.

Runbook: queue backlog or dead letters

1. Check whether workers are running and can reach PostgreSQL.
2. Confirm the backlog is not a single poisoned job: inspect the oldest
   dead-lettered execution and its audit trail.
3. If a code or configuration change caused it, roll back the worker deployment
   first. Jobs remain durable in the outbox.
4. Do not edit `queue_jobs` directly except to resolve a confirmed stuck lease;
   prefer letting the lease expire and the job be reclaimed.
5. Re-drive a dead-letter only after the root cause is fixed and the execution
   is still in a non-terminal state. Record the operator, reason and time.
6. If the execution is terminal, leave it terminal. Replaying terminal work is
   not a valid remedy.

## 4. Classification or investigation is slow or stuck

1. Confirm worker health and the current execution state from the status API.
2. Check whether the LLM provider or MCP adapter is timing out. Both are
   bounded; exhausted retries escalate to `NEEDS_HUMAN_REVIEW`, they do not
   hang forever.
3. Verify the per-execution call and cost budgets were not exhausted. Budget
   exhaustion is intentional and results in escalation.
4. If the worker crashed mid-job, wait for the lease to expire, then confirm a
   second worker reclaimed it. The attempt counter fences the stale worker.
5. Never raise a timeout to make a stuck execution look healthy. Fix the
   dependency or let it escalate.

## 5. Evidence is missing or unreadable

1. `410` means the evidence passed its retention window. This is expected.
2. `415` means the evidence is binary and has no download path in this phase.
3. `503` on read means the stored content no longer matches its hash. Treat this
   as an integrity incident: stop the affected worker, preserve the object and
   audit rows, and follow the incident process.
4. `404` means the execution or evidence does not exist, or the caller lacks the
   dedicated evidence-reader token.

## 6. Rollback

The service is stateless except for PostgreSQL and the object store.

1. Redeploy the previous API and worker image. The schema is backward
   compatible within a release; check the migration note before rolling back a
   database migration.
2. Keep the queue running during an application rollback so accepted work is
   not lost. Workers of the previous version must tolerate rows written by the
   newer version; if not, pause worker scaling and drain before rollback.
3. Do not roll back a migration that has already deleted data. Restore from the
   last verified backup instead, into a separate database, and verify it before
   switching traffic using `scripts/run_restore_drill.py`.
4. Record the incident, the image digests, the migration revision and the
   verification result.

## 7. Audit export and shadow mode

- **Audit export.** `scripts/export_audit_events.py` reads a `(created_at, id)`
  cursor, writes bounded hash-chained batches to a JSONL file or an
  HMAC-signed HTTPS collector, and saves the checkpoint only after the sink
  accepts the batch. A crash can duplicate one batch; the collector deduplicates
  by the `Idempotency-Key` (the batch id). Alert on export lag; do not reset the
  checkpoint to skip records.
- **Shadow mode.** `SHADOW_MODE_ENABLED=true` is the Stage 1 rollout. It records
  `shadow.classification_recorded` and escalates to human review; it cannot
  patch, validate, open a pull request or record a human decision. Compare the
  shadow classification with the reviewer's eventual outcome before promoting
  any mutating capability.

## 8. Incident checklist

1. Declare severity and the incident channel.
2. Freeze deploys and, if credentials may be exposed, revoke the affected
   webhook/API/LLM/Git tokens and rotate the human decision token, reviewer
   assertion secret and audit-export signing key.
3. Preserve audit records, object-store content and worker logs. Do not purge.
4. Contain: scale workers to zero if they are making unsafe changes; the outbox
   keeps work.
5. Eradicate and recover using the backup/restore or DR runbook.
6. Verify with `/health/ready`, a signed synthetic event and the golden
   evaluation oracle run.
7. Write the post-incident review and link it to the security-controls document.

## 9. Related documents

- [`docs/observability.md`](observability.md) — metrics, dashboards, alerts.
- [`docs/runbooks/backup-restore.md`](runbooks/backup-restore.md).
- [`docs/runbooks/disaster-recovery.md`](runbooks/disaster-recovery.md).
- [`docs/runbooks/retention-and-deletion.md`](runbooks/retention-and-deletion.md).
- [`docs/threat-model.md`](threat-model.md).
- [`docs/security-controls.md`](security-controls.md).
