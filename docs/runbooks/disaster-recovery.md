# Runbook — disaster recovery

Use this runbook when a normal rollback cannot restore service. For routine
backup and restore, use [`backup-restore.md`](backup-restore.md).

## 1. Scenarios

| Scenario | Detection | Recovery path |
| --- | --- | --- |
| PostgreSQL volume loss | Readiness fails, database unreachable, data directory gone | Restore the latest verified dump into a new instance; verify; repoint the service |
| Object-store loss | Evidence reads fail integrity/availability; manifest verify fails | Restore the snapshot; if unavailable, executions with affected evidence escalate to human review |
| Corrupted audit history | Hash chain check fails or a trigger is missing | Treat as an integrity incident; restore into isolation, compare, do not silently rebuild |
| Credential compromise | Unexpected writes, token use from an unknown source, provider alerts | Revoke and rotate all affected tokens, freeze writes, preserve logs, follow the incident checklist |
| Ransomware or destructive operator error | Mass deletion or encryption of volumes | Isolate the environment, restore from immutable backups, do not pay or negotiate through the service |
| Region or platform outage | Provider status, multiple dependencies unavailable | Fail over to the reviewed secondary region if one exists; otherwise restore in a new region from offsite backups |
| Bad release with a destructive migration | Error after deploy, data missing | Stop workers, roll back the image, restore the pre-migration backup into isolation, verify, then switch |

There is no autonomous production deployment in this system, so a bad release
is always a human action and is always reversible at the application layer.

## 2. Decision sequence

1. **Declare** the incident and severity; open the incident channel.
2. **Contain.** Scale workers to zero and, if credentials may be exposed, block
   API access at the edge. The outbox makes this safe: accepted work is durable.
3. **Preserve.** Snapshot logs, audit rows, object-store state and the current
   database before any destructive recovery step.
4. **Choose the recovery point.** Prefer the latest backup that passes
   verification over the newest unverified copy.
5. **Recover into isolation.** Restore and verify in a separate environment.
6. **Validate.** `/health/ready`, a signed synthetic event through the full
   pipeline in a test repository, evidence integrity reads and the golden
   evaluation oracle run.
7. **Cut over.** Switch traffic, then scale workers. Watch queue depth, dead
   letters, error rate and cost.
8. **Review.** Record actual RPO/RTO, data loss, operator actions and follow-up
   work.

## 3. Recovery point and time

The proposed objectives in the backup runbook are inputs to the decision, not a
guarantee. During an incident:

- State the actual recovery point achieved, not the intended one.
- If the newest backup is suspect, go back one generation and record the gap.
- Never resume workers on an unverified restore, even under time pressure.

## 4. Integrity-specific recovery

Audit chain:

1. Do not delete or rewrite audit rows.
2. Export the affected execution chain and its hashes for the security team.
3. Restore the database into isolation and compare the chain with the exported
   copy.
4. If the only discrepancy is a legitimate restore boundary, document it. If a
   record changed, treat it as a security incident.

Evidence integrity:

1. A hash mismatch on read is an integrity incident, not a retryable error.
2. Preserve the object and metadata row for forensics.
3. Restore the object from backup if the manifest verifies; otherwise mark the
   evidence as unavailable and let the execution escalate.

Credential compromise:

1. Rotate `CI_WEBHOOK_SECRET`, `API_AUTH_TOKEN`, `API_EVIDENCE_READ_TOKEN`,
   `HUMAN_DECISION_TOKEN`, the LLM key and the Git provider credential.
2. Revoke sessions and provider tokens at the source.
3. Review audit and access logs for actions taken with the compromised token.
4. Re-deploy with the new secret versions; never put secrets in a manifest.

## 5. Communication

- Notify the CI owner, the platform owner and the security owner.
- State impact in workflow terms: ingestion stopped, evidence unavailable,
  classification degraded to human review, or pull-request creation paused.
- Do not include evidence text, prompts or credentials in incident messages.

## 6. Exit criteria

- Verified restore and passing `verify_backup.py`.
- `/health/ready` green and queue draining.
- A signed synthetic event completes the expected stage in a test repository.
- Credentials rotated if compromise is suspected.
- Incident review scheduled and linked from
  [`docs/security-controls.md`](../security-controls.md).
