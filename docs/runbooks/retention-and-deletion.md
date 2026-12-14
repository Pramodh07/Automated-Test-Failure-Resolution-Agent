# Runbook — retention and deletion

Retention exists to limit how long redacted evidence and workflow records are
kept. Deletion is an audited operation with a fixed order: object first, then
metadata. Audit rows are never deleted by the service.

## 1. Policy

| Data | Retention | Mechanism |
| --- | --- | --- |
| Evidence objects | `EVIDENCE_RETENTION_DAYS` (default 30, maximum 3650) | `expires_at` on each evidence row; audited purge |
| Evidence metadata | Same window as the object | Deleted in the same purge transaction |
| Execution and event rows | Deployment policy; not automatic in this phase | DBA-owned, with audit `SET NULL` so history survives |
| Audit rows | Deployment policy; append-only | Never updated or deleted by the service |
| Validation reports | `expires_at` where stored as evidence | Purged with evidence |
| Backups | Backup policy, not the application | Platform retention and legal hold |

Retention is per artifact, not per execution. A long-running execution can have
older evidence expire first; that is intentional.

## 2. Scheduled purge

The purge job is idempotent and audited. Run it from a trusted operator
environment:

```bash
uv run python scripts/purge_expired_evidence.py
```

or in Kubernetes, from the CronJob in `deploy/kubernetes/cronjob-purge.yaml`.
The job batches deletes, stops when a batch is not full, and logs only the total
count.

## 3. What deletion does

For each expired item:

1. Delete the object from the artifact store by its content-addressed key.
2. Delete the evidence metadata row.
3. Append an audit event recording the purge, the execution and the count.

A failure to delete the object must not silently delete the metadata first. The
service treats a partial failure as an error and leaves the item for the next
run, so a retry is safe.

## 4. Manual deletion requests

There is no self-service deletion endpoint. For an approved erasure request:

1. Confirm the requester's authority and the exact execution/evidence scope.
2. Pause the purge job only if it would race the manual work.
3. Delete the evidence through the application service or the review script,
   never by hand-editing the database and storage separately.
4. Record the ticket, operator, scope, time and audit event ID.
5. Verify the object is gone and the metadata row is gone.
6. Resume the purge job.

Do not delete audit rows. If a legal requirement demands it, that is a separate,
formally approved process outside this service.

## 5. Verification

```bash
# Expired evidence must be rejected or gone
uv run pytest tests/unit/test_evidence_service.py -k purge
```

Operational checks:

- The purge job exit code is zero.
- The audit log contains one purge event per run with a plausible count.
- `evidence` has no rows past `expires_at` after the run.
- The object store has no objects without metadata after the run.

## 6. Incident cases

| Case | Action |
| --- | --- |
| Purge deleted unexpired data | Stop the job, preserve logs, treat as an incident, restore from backup if required |
| Object remains after metadata deletion | Integrity incident: investigate the storage adapter before the next run |
| Purge takes too long | Reduce batch size; do not disable auditing to speed it up |
| Legal hold required | Disable the scheduled job for the affected scope, document the hold, and do not purge until released |
| Backup contains expired evidence | Backups follow backup retention; restore only the scope needed, then re-run the purge |
