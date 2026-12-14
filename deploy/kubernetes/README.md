# Kubernetes deployment assets

These manifests are **review-ready, not approved**. A named platform owner and a
named security owner must review them, the generated pod security settings and
the network policy before anything is applied to a real cluster.

## What is included

| File | Purpose |
| --- | --- |
| `namespace.yaml` | Namespace with restricted Pod Security Standards |
| `serviceaccount.yaml` | Token-mount-disabled service account |
| `configmap.yaml` | Non-secret settings; production fail-closed values |
| `objectstore-pvc.yaml` | Encrypted ReadWriteMany volume for the local store |
| `job-migrate.yaml` | One-shot Alembic migration before rollout |
| `deployment-api.yaml` | API, probes, resources and hardened security context |
| `deployment-worker.yaml` | Durable worker and private metrics listener |
| `service.yaml` | ClusterIP API service and headless worker metrics service |
| `networkpolicy.yaml` | Default-deny plus explicit DNS, DB, OTLP, LLM and scrape paths |
| `cronjob-purge.yaml` | Audited evidence-retention job |
| `pdb.yaml` | Voluntary-disruption budgets |
| `secret.example.yaml` | Template only; provision the real Secret out of band |
| `ingress.example.yaml` | Template only; requires host and TLS approval |
| `kustomization.yaml` | The reviewable resource set |

## Before applying

1. Mirror the image internally and pin it by digest. Replace
   `REPLACE_WITH_INTERNAL_REGISTRY` and `REPLACE_WITH_IMAGE_DIGEST` in the API,
   worker, migration and purge manifests.
2. Replace `REPLACE_WITH_APPROVED_MODEL`, the repository allowlist and every
   other `REPLACE_WITH_*` value with reviewed values.
3. Provision `test-resolution-secrets` with `DATABASE_URL`,
   `CI_WEBHOOK_SECRET`, `API_AUTH_TOKEN`, a **distinct**
   `API_EVIDENCE_READ_TOKEN`, a **distinct** `HUMAN_DECISION_TOKEN` and
   `LLM_API_KEY`. Staging and production refuse to start with empty or reused
   secrets.
4. Review `networkpolicy.yaml`. NetworkPolicy cannot match DNS names, so the
   LLM and Git provider ranges must be resolved to approved CIDRs. Never use
   `0.0.0.0/0`, private ranges or link-local ranges. The metadata endpoint is
   excluded by construction because egress is default-deny.
5. Review `objectstore-pvc.yaml`. The local backend needs a shared RWX volume
   because the API reads evidence and the worker writes it. If RWX is not
   available, co-locate the pods on one node or deploy the reviewed object-store
   adapter instead. Do not silently attach separate RWO volumes.
6. Enable `PATCH_CREATION_ENABLED`, `PR_CREATION_ENABLED`,
   `VALIDATION_ENABLED` or `HUMAN_DECISIONS_ENABLED` only after the matching
   rollout stage in specification section 12.3 is approved. They are off here.

## Apply

```bash
kubectl apply -k deploy/kubernetes
kubectl -n test-resolution rollout status job/test-resolution-migrate
kubectl -n test-resolution rollout status deployment/test-resolution-api
kubectl -n test-resolution rollout status deployment/test-resolution-worker
```

The migration Job is applied with the release. Delete it before the next
release (`kubectl -n test-resolution delete job test-resolution-migrate`) or use
a unique name per release in your GitOps pipeline.

## Verify

```bash
kubectl -n test-resolution get pods,svc,pvc,networkpolicy
kubectl -n test-resolution exec deploy/test-resolution-api -- \
  python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/health/ready').status)"
```

Then send a signed synthetic event from a trusted operator environment and
confirm it reaches `queued` or later in the status API. Scrape `/metrics` only
from the monitoring namespace.

## Rollback

1. Redeploy the previous image digests for the API and worker.
2. Do not roll back a destructive migration. Restore the verified pre-migration
   backup into isolation first; see
   [`docs/runbooks/backup-restore.md`](../../docs/runbooks/backup-restore.md).
3. Keep the outbox intact. Accepted work survives an application rollback.
4. Record the image digests, migration revision and verification outcome.

## Known limitations

- The local object-store backend is for single-tenant encrypted-volume
  deployments. S3 support fails closed until an adapter and its access controls
  are reviewed.
- The local validation runner is not a hostile-code sandbox. Production must use
  a digest-pinned, network-isolated runner image; the network policy here is a
  minimum, not a substitute for per-run isolation.
- Audit export to the approved SIEM is environment-specific and is not
  configured by these manifests.
- These manifests assume a PostgreSQL instance reachable in another namespace.
  They do not deploy a production database.
