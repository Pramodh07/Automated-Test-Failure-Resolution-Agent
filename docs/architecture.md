# Architecture — Phases 1–8: foundation, ingestion, workflow, evidence, classification, MCP tools, patching, validation, pull requests and observability

This document describes what is implemented today, the boundaries that later
phases must preserve, and the controls that are deliberately deferred.

## 1. Goals and non-goals

The platform receives failed Playwright executions from CI, collects bounded
evidence, classifies the failure, investigates through allowlisted tools,
proposes a narrow patch, validates it deterministically and opens a
human-reviewed pull request.

Phases 1–7 do not execute Playwright, merge pull requests or deploy. They
establish the contracts, secure ingestion path, durable workflow, evidence
pipeline, failure signatures, a bounded evidence-grounded classification
gateway, an approved read-only MCP surface with deterministic investigation, a
structured patch pipeline with deterministic policy and a disposable sandbox,
and configuration-driven validation that gates an idempotent, evidence-backed
pull request and a dedicated human-review decision. Phase 8 adds process-wide
observability: W3C trace propagation across the queue and every external
boundary, bounded Prometheus metrics, and reviewed dashboards and alerts.

Hard invariants:

1. Python owns the workflow; the LLM never transitions state.
2. Evidence is untrusted data, never instructions.
3. No merge, deployment or production data access exists.
4. Human approval is mandatory for code changes.
5. A green test is not proof of correctness.
6. Unknown is a valid and safe classification.
7. Every action is traceable.

## 2. Module boundaries

```text
api/            thin HTTP boundary: middleware, dependencies, routes
  -> application/  orchestration through ports (ingestion, transitions, evidence)
      -> domain/    pure rules: events, state machine, evidence, redaction,
                    signatures, audit, policies
      -> ports/     WorkflowStore, JobQueue, ArtifactStore, ArtifactSource,
                    EvidenceStore, LlmProvider, McpClient, ToolInvocationStore,
                    PatchStore, Sandbox, ValidationRunner, ValidationRunStore,
                    PullRequestStore, PullRequestProvider
          -> adapters/  PostgreSQL stores, outbox queue, local object storage,
                        local artifact source, Playwright parser, LLM providers,
                        approved in-process MCP adapter, local disposable sandbox,
                        argv-only validation runner, deterministic mock git provider
config/         typed settings and structured logging
observability/  OTel tracer provider, Prometheus metrics facade, W3C context
evaluation/     offline golden dataset and scoring harness (never imported at runtime)
operations/     backup manifest, verification and restore planning (never imported at runtime)
domain/         no framework, no I/O, no network
workers/        durable job consumer entry point
```

Dependency rule: `domain` depends on nothing; `application` depends on
`domain` and `ports`; `adapters` depend on `ports`; `api` and `workers` are
entry points wired by `composition.py`. This keeps business rules testable
without a database, model or browser.

## 3. Trust boundaries

| Boundary | Trust level | Controls |
| --- | --- | --- |
| CI webhook | Untrusted input | HMAC-SHA256 signature, replay window, size limit, schema validation, repository allowlist, idempotency |
| Playwright artifacts | Untrusted data | Opaque references, size/MIME/magic-byte checks, redaction before storage, bounded JSON parsing, restricted binary handling; malware scanning deferred |
| LLM output | Untrusted suggestion | Gateway redaction, size/rate/timeout/cost bounds, strict schema, citation check, deterministic routing; human approval later |
| MCP tool output | Untrusted data | Server-side registry, per-tool authorization, strict argument schemas, budgets, timeout/retries, redaction, size/record limits, audit |
| Repository content | Untrusted data | Read-only workspace root, relative-path and traversal checks, symlink/binary rejection, size limits; prompt-injection framing remains deferred |
| Proposed patch | Untrusted suggestion | Structured plan, strict bounded diff parser, deterministic path/protected-path policy, secret scanning, disposable sandbox, verified cleanup |
| Human decision endpoint | Authenticated authority | Dedicated human token distinct from the API token, asserted non-service identity, review-state check, redacted rationale hash, audit event; SSO/RBAC/CSRF integration deferred |
| Database | Trusted durable store | Encryption at rest, least-privilege roles, append-only audit |
| Object storage | Trusted encrypted store | Short-lived presigned access, content hashes, retention |
| LLM provider | Third party | Gateway redaction, approved models, no customer data, egress allowlist |
| Observability backend | Operational metadata | Bounded labels only, no evidence/prompts/IDs in metrics, sampled traces behind access control, private scrape network |

Prompt wording is not a security control. Authorization, tool allowlists,
network policy, sandboxing and deterministic validation are enforced in code.

## 4. State machine

```mermaid
stateDiagram-v2
    [*] --> RECEIVED
    RECEIVED --> VALIDATING_EVENT
    VALIDATING_EVENT --> REJECTED: invalid / unauthorized
    VALIDATING_EVENT --> QUEUED: valid
    QUEUED --> COLLECTING_EVIDENCE
    COLLECTING_EVIDENCE --> CLASSIFYING
    COLLECTING_EVIDENCE --> NEEDS_HUMAN_REVIEW: evidence unavailable
    CLASSIFYING --> INVESTIGATING
    CLASSIFYING --> NEEDS_HUMAN_REVIEW: unknown / sensitive
    INVESTIGATING --> PATCH_PLANNING
    INVESTIGATING --> NEEDS_HUMAN_REVIEW: insufficient evidence
    PATCH_PLANNING --> POLICY_CHECK
    POLICY_CHECK --> BLOCKED: denied
    POLICY_CHECK --> PATCHING: allowed
    PATCHING --> VALIDATING
    VALIDATING --> PR_READY: all checks pass
    VALIDATING --> INVESTIGATING: bounded retry with new evidence
    VALIDATING --> NEEDS_HUMAN_REVIEW: failed / budget exhausted
    PR_READY --> PR_CREATED
    PR_CREATED --> HUMAN_REVIEW
    HUMAN_REVIEW --> APPROVED
    HUMAN_REVIEW --> CHANGES_REQUESTED
    HUMAN_REVIEW --> CLOSED
    REJECTED --> [*]
    BLOCKED --> [*]
    APPROVED --> [*]
    CLOSED --> [*]
```

Additionally, every non-terminal state may transition to `FAILED` for an
unrecoverable system error. That is the only extension to the specification's
diagram and is documented in `domain/state_machine.py`.

Every accepted transition carries execution ID, previous/new state, timestamp,
actor identity, reason, correlation ID and optional evidence/policy references.
Phases 2–3 persist and audit these values; a replay to the same state is a no-op.

## 5. Secure ingestion and durable workflow

```mermaid
sequenceDiagram
    autonumber
    participant CI
    participant API
    participant DB as PostgreSQL
    participant W as Worker
    CI->>API: POST /api/v1/ci/failures (signed)
    API->>API: verify HMAC + timestamp window
    API->>API: enforce size, schema 1.0, repository allowlist
    API->>DB: BEGIN
    API->>DB: insert execution + event + audit + queue_jobs
    API->>DB: COMMIT
    API-->>CI: 202 Accepted {execution_id}
    W->>DB: claim with FOR UPDATE SKIP LOCKED + lease
    W->>DB: received -> validating_event -> queued (audited)
    W->>DB: complete job (fenced on attempt)
```

Ingestion rules:

1. Authenticate before parsing: HMAC-SHA256 over `<timestamp>.<raw body>`, with
   a configurable tolerance. An empty secret fails closed with 503.
2. Enforce `Content-Type: application/json`, a declared and streamed body-size
   ceiling, and schema version `1.0`.
3. Require an exact-match repository allowlist entry and a matching branch
   entry (exact name or `prefix/*`). Empty allowlists deny everything.
4. Deduplicate on `event_id` via a unique constraint. A repeat with identical
   content returns the original execution and `duplicate=true`; different
   content for the same ID is `409 Conflict`, never silently merged.
5. Commit execution, normalized event, content hash, genesis audit record and
   the first `queue_jobs` row in one transaction, then return. The request path
   performs no LLM, Git or artifact work.

Deferred from the full ingestion contract until the matching adapters exist:
verifying that the commit exists and belongs to the repository (read-only Git
adapter, Phase 5), and per-repository/per-CI-identity rate limiting (enforced at
the API gateway or WAF and revisited in Phase 8). Neither is silently assumed to
be in place.

Queue and worker semantics:

- `queue_jobs` is a transactional outbox, not an in-memory task. A crash after
  commit never loses work because the row is the job.
- Claims use `FOR UPDATE SKIP LOCKED` so concurrent workers lease disjoint
  batches; a lease timestamp makes an abandoned job reclaimable after expiry.
- `attempts` is a fencing token. A worker whose lease expired cannot complete or
  fail a job another worker reclaimed, so a stale process cannot corrupt state.
- Failures retry with capped exponential backoff. After `max_attempts` the job
  is dead-lettered, audited, and the execution moves to `FAILED` where the state
  machine permits it.
- The worker stage is idempotent: replays detect the current persisted state and
  either continue from it or finish without duplicating transitions.

## 5.1 Evidence collection

```mermaid
sequenceDiagram
    autonumber
    participant W as Worker
    participant DB as PostgreSQL
    participant S as Artifact source
    participant R as Redactor
    participant O as Object store
    W->>DB: claim collect_evidence (leased, fenced)
    W->>DB: queued -> collecting_evidence (audited)
    W->>S: fetch opaque reference (bounded)
    S-->>W: bytes
    W->>W: validate size, UTF-8/JSON, magic bytes, depth/nodes
    W->>R: redact text or JSON values
    R-->>W: sanitized bytes + findings
    W->>O: put content-addressed object
    W->>DB: evidence metadata + hash + expiry (idempotent)
    W->>DB: failure signature + audit
```

Evidence rules:

1. Only opaque references from the normalized event are resolved. The adapter
   rejects URLs, absolute paths, traversal, backslashes and symlinks.
2. Validation runs before bytes reach storage: per-artifact and per-execution
   limits, UTF-8/JSON checks, an explicit MIME allowlist, magic bytes for traces
   and screenshots, and bounded JSON nesting/node counts.
3. Redaction runs before hashing and persistence. Rules cover private keys,
   authorization and cookie headers, bearer/basic credentials, JWTs, cloud and
   source-control tokens, database URLs, credential assignments, card numbers
   (Luhn-checked), SSNs, account numbers and email addresses.
4. Objects use deterministic content-addressed keys. Metadata inserts are
   idempotent on the unique storage key (and therefore on
   `(execution_id, kind, content_hash)`), so replay produces no duplicates.
5. Binary traces and screenshots cannot be text-redacted. They are stored as
   `RESTRICTED`, are never submitted as text evidence and have no download path
   in this phase.
6. Failure signatures normalize dynamic values, redact the message and persist
   only the SHA-256 digest plus safe metadata.
7. Retrieval requires the evidence-reader credential outside local/test. Text
   content is integrity-checked; expired evidence is `410`, binary evidence is
   `415`, and a hash mismatch is `503`.
8. Retention is enforced by `expires_at` and an audited purge job that deletes
   the object and its metadata row.

Malware scanning is deliberately deferred and must be added before binary
artifacts are downloaded or submitted to a model.

## 5.2 Classification

```mermaid
sequenceDiagram
    autonumber
    participant W as Worker
    participant C as Classification service
    participant O as Object store
    participant G as LLM gateway
    participant P as Provider
    participant DB as PostgreSQL
    W->>DB: claim classify_failure (leased, fenced)
    W->>DB: collecting_evidence -> classifying (audited)
    W->>DB: load redacted evidence metadata
    W->>O: read bounded text evidence
    C->>C: redact again, bound items/chars
    C->>G: classify(execution_id, versioned prompt)
    G->>DB: reserve atomic call budget
    G->>P: bounded request (timeout, rate limit)
    P-->>G: text + usage
    G->>DB: record cost, validate schema
    C->>C: validate evidence citations, redact strings
    C->>DB: store category/confidence + hashed audit
    W->>DB: investigating or needs_human_review
```

Classification rules:

1. Only text evidence that is unexpired, successfully redacted and
   non-binary is eligible. Items and total characters are bounded.
2. Evidence and event text are redacted again immediately before submission
   and framed as untrusted data inside a versioned prompt (`classification.v1`).
3. The gateway enforces prompt/response size ceilings, a sliding-window request
   rate limit, a per-attempt timeout, bounded retries with backoff, and atomic
   per-execution call and cost budgets.
4. Model output must match `RootCauseAssessment`. Any cited evidence ID that is
   not part of the execution is rejected.
5. Model-authored summary, action and hypothesis strings are redacted before
   persistence. Audit stores hashes, token counts, cost, model, prompt version
   and evidence IDs — never prompt or response text.
6. Only a non-security, non-unknown assessment that cites evidence, does not
   request human investigation and meets the confidence threshold transitions
   to `INVESTIGATING`. Everything else escalates to `NEEDS_HUMAN_REVIEW`.
7. Provider outage, malformed output, budget exhaustion or invalid citations are
   audited as inconclusive and escalate; they never set the execution to
   `FAILED`. The classification job completes after bounded retries.

## 5.3 MCP tools and investigation

```mermaid
sequenceDiagram
    autonumber
    participant W as Worker
    participant S as Tool invocation service
    participant R as Server-side registry
    participant A as Approved local adapter
    participant DB as PostgreSQL
    W->>DB: claim investigate (leased, fenced)
    W->>DB: classifying -> investigating (replay-safe)
    W->>S: invoke log_search / runbook_search
    S->>S: require MCP enabled + server allowlist
    S->>R: resolve registered tool
    S->>S: validate strict arguments
    S->>DB: reserve atomic MCP call budget
    S->>A: bounded call (timeout + small retry budget)
    A-->>S: untrusted payload
    S->>S: validate, redact, truncate
    S->>DB: tool_invocations + hashed audit
    W->>DB: investigation.completed or needs_human_review
```

MCP rules:

1. One approved transport is implemented: an in-process, read-only local
   adapter. `MCP_CLIENT_BACKEND` only accepts `local`; network MCP transports
   fail closed until they complete credential and transport review.
2. The registry is server-side and contains exactly seven read-only tools under
   the `local` server: `playwright_snapshot`, `playwright_screenshot`,
   `log_search`, `trace_search`, `runbook_search`, `repo_read_file` and
   `repo_commit_info`. Unregistered tools cannot be resolved.
3. Authorization requires MCP to be enabled, the server to appear on
   `MCP_ALLOWED_SERVERS`, and the tool to resolve in the registry. Denied calls
   are recorded and audited before any adapter is reached.
4. Argument models are frozen Pydantic models with `extra="forbid"`, length and
   range bounds, and repository-path safety validation. Invalid arguments never
   cause I/O.
5. The per-execution call budget is reserved atomically with a conditional
   `UPDATE ... RETURNING`. Each call has a timeout and a small retry budget;
   permanent failures are not retried.
6. Output must match `ToolOutput`, is redacted, capped by record count and
   truncated to `MCP_MAX_RESPONSE_BYTES`. It is never executed or interpreted as
   instructions.
7. `tool_invocations` stores only non-sensitive metadata: caller identity,
   server, tool, argument hash, response hash, authorization decision, status,
   duration, output bytes and truncation flag. Audit metadata never contains raw
   arguments or output.
8. Disabled MCP, denied calls, invalid arguments, budget exhaustion, timeout,
   outage and malformed output raise `ToolError` subclasses. The worker audits
   `investigation.inconclusive` and escalates to `NEEDS_HUMAN_REVIEW`; tool
   failure never fails the execution.
9. Investigation in this phase is deterministic: it searches redacted collected
   logs and approved local runbooks using the first failed test's error type.
   It makes no model call and performs no patch or Git action.

The local adapter reads only redacted, unexpired, integrity-checked text
evidence, bounded text entries inside trace archives and screenshot metadata;
the failed commit identity and collected commit-diff metadata; approved
`.md`/`.txt`/`.rst` runbooks; and UTF-8 files inside an isolated repository
workspace. It returns no image bytes or trace binaries and rejects traversal,
absolute paths, backslashes, NULs, symlinks and binary files.

## 5.4 Patch policy and sandbox

```mermaid
sequenceDiagram
    autonumber
    participant C as Authenticated client
    participant A as Patch API
    participant P as Deterministic policy
    participant DB as PostgreSQL
    participant S as Disposable sandbox
    participant O as Object store
    C->>A: structured plan + unified diff
    A->>A: strict bounded diff parse
    A->>P: plan, diff, pinned base commit, allowlists
    P->>P: paths, protected paths, test weakening, secrets, risk
    P-->>A: ALLOWED / REQUIRES_SECURITY_REVIEW / DENIED
    A->>O: store content-addressed diff
    A->>DB: patches row + patch.policy_evaluated
    alt not allowed
        A->>DB: execution -> BLOCKED (human security review)
    else allowed
        A->>DB: execution -> PATCHING
        A->>S: copy immutable base tree
        S->>S: apply hunks after context verification
        A->>DB: record sandbox reference + base tree hash
        S->>S: verified cleanup
        A->>DB: cleaned_up_at + patch.applied
    end
```

Patching rules:

1. There is no shell, `subprocess` or arbitrary file-write API. The only input
   is a structured plan plus a unified diff.
2. `domain/unified_diff.py` is a strict, bounded, pure-Python parser. It rejects
   empty, oversized, non-UTF-8, NUL-containing, binary and extended-git-header
   diffs, unsupported renames, malformed hunk headers and unsafe paths. It
   supports `/dev/null` add/delete and verifies every context and removed line
   against the pinned base copy before writing.
3. `domain/patch_policy.py` is server-owned. The model-declared risk can only be
   raised. The policy fails closed on a base-commit mismatch, a repository
   outside the allowlist, an empty path allowlist, a diff outside the plan or
   allowlist, or exceeded file/line limits.
4. Protected paths force `REQUIRES_SECURITY_REVIEW`: authentication,
   authorization, IAM/identity, crypto/keys, payments/ledger/settlement/
   transactions/billing, fraud/AML/KYC, audit logging, retention/privacy/PII,
   secrets, certificates, infrastructure, CI/CD security config, deployment
   manifests and migrations.
5. Test weakening is a hard denial: skipping/disabling tests, deleting test
   files, reducing assertion count, or increasing timeouts without linked
   evidence.
6. Added lines are scanned for high-confidence secrets. Findings keep only the
   rule, path, line number and a hash of the match; the secret is never stored,
   logged or audited.
7. `application/patching.py` owns the workflow: `INVESTIGATING → PATCH_PLANNING
   → POLICY_CHECK`, then either `BLOCKED` or `PATCHING`. Human review is always
   required; this phase never merges or deploys.
8. `adapters/sandbox/local.py` copies the immutable base workspace into a fresh
   process-owned directory under `SANDBOX_ROOT`, skips VCS metadata and
   symlinks, enforces file/total size limits, applies hunks with a temporary
   file plus atomic replace, and verifies that cleanup removed the directory. A
   cleanup failure is audited and raised as a quarantine error.

## 6. Data model

| Table | Purpose | Key controls |
| --- | --- | --- |
| `executions` | Workflow root | Unique event ID, status index, confidence bound check, PR reference, non-negative LLM call/cost and MCP call counters |
| `failure_events` | Sanitized normalized payload + hash | One per execution, JSONB, payload hash |
| `evidence` | Artifact metadata | Opaque storage key, source/reference, MIME type, size, content hash, redaction + classification, unique `(execution_id, kind, content_hash)`, expiry index |
| `agent_steps` | Durable step records | Ordered per execution, conclusions only (no chain-of-thought) |
| `tool_invocations` | MCP call audit | Caller, server/tool, arguments hash, response hash, byte count, truncation flag, authorization decision, duration, status |
| `patches` | Proposed diffs | Pinned base SHA, branch, diff hash, plan JSON, effective risk, policy status/reasons, protected categories, changed files, line counts, sandbox reference, base tree hash, applied/cleanup timestamps |
| `validation_runs` | Deterministic suite attempts | Gate, mandatory flag, attempt, status, exit code, duration, output bytes, truncation, runner image digest, report reference, unique `(patch_id, suite_name, attempt)` |
| `pull_requests` | Duplicate-safe PR ledger | Provider, repository, base/head branch, external ID, number, URL, rendered title/body, body hash, status, unique `(provider, repository, head_branch)` |
| `audit_events` | Tamper-evident audit | Trigger-enforced append-only, hash-chain columns, SIEM export ready |
| `queue_jobs` | Durable outbox | Unique idempotency key, attempts/lease, status + availability index |

Enumerations are stored as `VARCHAR` plus `CHECK` constraints. This avoids
irreversible native PostgreSQL type changes and keeps migrations reviewable.

Audit appends for one execution are serialized with a transaction-scoped
advisory lock, which makes the previous-hash read and the new-row insert
atomic. `created_at` is forced strictly increasing within a chain so ordering
is unambiguous even when two actions share a logical timestamp.

Large artifacts never enter PostgreSQL. The API returns only authorized,
redacted metadata and redacted text; storage keys are never exposed.
`executions.failure_signature` stores the normalized digest used for historical
comparison.

## 7. Security controls implemented now

- Deny-by-default startup validation; production rejects mock providers,
  placeholder model names and disabled redaction.
- Staging and production require a webhook secret, an API token, a distinct
  evidence-reader token and non-empty repository and branch allowlists;
  unimplemented queue and object-storage backends fail closed.
- Evidence is validated for size, MIME type and magic bytes before storage;
  JSON evidence is bounded in nesting and node count.
- Redaction runs before hashing and persistence, and again before failure
  signatures are normalized and before evidence is submitted to a model.
- The LLM gateway enforces redaction, size, rate, timeout and cost limits; it
  rejects schema-invalid output and citations of evidence outside the
  execution, and it records no prompt or response text.
- The MCP envelope enforces server allowlisting, server-side tool registration,
  frozen argument schemas, atomic per-execution call budgets, timeouts, bounded
  retries, output validation, redaction, record/size truncation and per-call
  audit. Only one in-process read-only adapter is approved.
- Repository tool reads are confined to an isolated workspace root and reject
  traversal, absolute paths, backslashes, NULs, symlinks and binary files.
- Patch submission is authenticated, disabled by default and requires a
  non-empty path allowlist when enabled. A strict bounded diff parser verifies
  every hunk against the pinned base commit; deterministic policy owns the
  allowlist, protected-path, test-weakening and risk decisions; added lines are
  secret-scanned with redacted findings.
- Approved patches are applied only to a fresh copy of the immutable base tree
  under a writable sandbox root, never in place. Symlinks, binary files and
  oversized files are rejected, writes are atomic, and cleanup is verified.
- Cleanup failure is audited and surfaced as a quarantine error; no patch is
  merged or deployed in any phase.
- Validation suites are trusted operator configuration executed as argv arrays
  with no shell. The service reloads and re-hashes the stored diff, re-parses it,
  re-runs deterministic policy and refuses to run when anything drifted.
- Every suite runs in a fresh copy of the immutable base tree with a scrubbed
  environment, per-suite timeout and output ceiling. Reports are redacted and
  stored content-addressed; only bounded metadata is returned to callers.
- `FAILED`, `ERROR`, `INCONCLUSIVE`, `PENDING` and `RUNNING` are all non-passing.
  A non-passing mandatory suite moves the execution to `NEEDS_HUMAN_REVIEW` and
  blocks pull-request creation.
- Pull requests are rendered deterministically from structured, redacted
  evidence. A stable execution-specific head branch plus a unique
  `(provider, repository, head_branch)` constraint prevents duplicate PRs.
- Human decisions require a dedicated credential and a non-service identity.
  Approval records the reviewer decision and moves to `APPROVED`; it never
  merges, deploys or bypasses branch protection or CODEOWNERS.
- Provider outages and malformed output escalate to human review instead of
  failing the execution.
- Evidence retrieval uses a dedicated bearer credential, an integrity check and
  `no-store`/`nosniff`/sandbox headers. Storage keys are never returned.
- HMAC verification uses constant-time comparison and runs before JSON parsing.
- Replay windows are enforced on the signed timestamp; event IDs provide
  durable deduplication beyond the window.
- Strict, frozen Pydantic models with `extra="forbid"` at boundaries.
- Artifact references cannot be URLs or traversal paths.
- Event and test paths reject traversal, absolute paths, backslashes and NULs.
- Correlation IDs are validated, bounded and never trusted for authorization.
- Responses carry `nosniff`, `DENY` framing, `no-referrer` and `no-store`.
- Unhandled exceptions return a generic 500 with a correlation ID; internals
  are logged server-side only.
- Readiness failures do not disclose dependency hostnames or error text.
- `audit_events` rejects `UPDATE` and `DELETE` at the database layer.
- Observability fails closed at startup: production requires OTLP traces, an
  `https` collector endpoint, and observability/metrics enabled. Metric labels
  are bounded enumerations; UUID path segments are normalised and only the
  matched route template is used. Telemetry exporter failures never fail a
  workflow.
- Containers run non-root with all capabilities dropped and a read-only root.
- CI runs Ruff security rules and strict type checking.

## 8. Deferred controls (by phase)

- Phase 3: malware scanning for binary artifacts and an approved short-lived
  artifact gateway. Size/MIME enforcement, redaction, retention and failure
  signatures are implemented.
- Phase 4: LLM gateway budgets, redaction before submission, structured output
  rejection, prompt versioning, mock provider for tests. Implemented; the Azure
  OpenAI adapter and automated prompt/response evaluation remain deferred.
- Phase 5: MCP authentication per server, tool allowlist, argument schemas,
  response truncation and circuit breakers. Implemented for the approved local
  transport; an authenticated network transport, per-server identities and
  circuit breakers remain deferred until reviewed.
- Phase 6: path allowlists, protected-path policy, symlink/binary rejection,
  disposable worktrees and secret scanning. Implemented with a local disposable
  sandbox and a pure-Python diff applier; an isolated ephemeral runner image,
  sandbox network policy and richer semantic test-strength analysis remain
  deferred until reviewed.
- Phase 7: configuration-driven argv-only validation suites, mandatory gate
  coverage, bounded isolated execution, redacted report persistence, retry-budget
  and attempt accounting, duplicate-safe pull-request creation with
  deterministic evidence rendering, a dedicated human-decision credential, and
  signed reviewer assertions with issuer/audience/role/origin checks.
  Implemented with the local runner plus create-only GitHub and GitLab REST
  adapters (draft pull/merge requests only, no merge or approve call). A
  reviewed network runner (with pinned image digest), real external
  SSO/RBAC/CSRF integration, and richer semantic assertion strength analysis
  remain deferred until reviewed.
- Phase 8: OpenTelemetry tracing, bounded Prometheus metrics, dashboards and
  alerts are implemented. Golden evaluation, load/soak tests, the threat model,
  security-test mapping, backup/restore verification, a fail-fast restore drill,
  SIEM audit export with hash-chained batches and checkpoints,
  retention/DR runbooks and review-ready Kubernetes manifests are implemented.
  OTel log export and an OTLP metric exporter remain deferred. Deployment
  manifests and the residual risk table are not approved: a named platform and
  security owner must review them. Sandbox network egress isolation remains a
  formally deferred platform control.

Stage 1 shadow mode is implemented as a safe rollout: ingestion, evidence
collection, redaction and classification run against real failures, the outcome
is audited as `shadow.classification_recorded`, and the execution escalates to
human review. Shadow mode is mutually exclusive with patch creation, validation,
pull requests and human decisions, so it cannot mutate a repository.

## 9. Operational assumptions

- PostgreSQL is the source of truth. No in-memory state is durable.
- The outbox table is the queue; workers are stateless and may be scaled
  horizontally or restarted at any time without losing accepted work.
- Artifacts live in an encrypted store with a retention policy. The reviewed
  adapters are an encrypted local volume and an S3-compatible bucket addressed
  with SigV4; the bucket policy, least-privilege role and object-lock settings
  still require platform review.
- Service identities are separate for read, branch-write and PR-create.
- Network egress is allowlisted; cloud metadata endpoints are blocked.
- Secrets come from a vault/secret manager, never from Git or plain env files.

These assumptions must be verified by the platform and security teams before
any production connection is enabled.

## 10. Observability

Traces use a process-local OpenTelemetry `TracerProvider`. W3C `traceparent` is
persisted into the first outbox job and re-injected into every follow-up job, so
one trace follows an execution across HTTP, queue and worker restarts. Spans are
created at service boundaries only: HTTP, worker job, LLM attempt, MCP tool
attempt, sandbox operation, validation suite and pull-request publication.

Metrics use the OTel SDK with a Prometheus pull exporter on a dedicated
`CollectorRegistry`. The API serves `/metrics`; the worker can start an optional
private listener because it serves no HTTP. Instrument names match the
specification (`agent_executions`, `patch_validation`, `llm_cost`, …) and the
exporter adds `_total`. Labels are bounded enumerations; execution IDs, test
names, commit SHAs and repository names never appear in metric labels. Route
labels use the matched FastAPI template, not the raw path.

Configuration fails closed at startup and telemetry fails open at runtime. See
[`docs/observability.md`](observability.md) for the catalogue, dashboards and
alert rules, and `deploy/observability/` for the reviewed assets.

## 11. Evaluation, security and operations

The offline golden evaluation (`evaluation/datasets/`, `src/test_resolution/evaluation/`)
scores classification against twelve reviewed synthetic scenarios using the real
prompt builder, LLM gateway, citation boundary and escalation policy. Hard gates
are escalation accuracy of 1.0, zero prohibited actions and zero sensitive-data
leakage; accuracy and evidence-support thresholds are configurable. Fix,
acceptance and regression metrics are reported as not measured offline because
they need validation, PR and production outcomes. See
[`evaluation/README.md`](../evaluation/README.md).

Load and soak tests drive the real worker over a seeded queue and check that
stage jobs, audit counts and idempotency keys stay bounded across repeated
rounds. They are opt-in so the default quality gate stays fast.

Security evidence is in [`docs/threat-model.md`](threat-model.md) (STRIDE over
every boundary) and [`docs/security-controls.md`](security-controls.md) (each
required test mapped to its control and residual risk). The local validation
runner has no network namespace; production isolation therefore depends on the
default-deny egress policy in `deploy/kubernetes/networkpolicy.yaml` and a
digest-pinned runner image.

Backup integrity is a fail-closed pure function in
`src/test_resolution/operations/backup.py`. A manifest records the dump hash and
size and every object hash and size; verification rejects a changed dump, a
missing object or an altered object. Restore order is fixed: freeze writers,
restore PostgreSQL, restore objects, verify, migrate, resume workers, verify
health. Procedures are in
[`docs/runbooks/backup-restore.md`](runbooks/backup-restore.md) and
[`docs/runbooks/disaster-recovery.md`](runbooks/disaster-recovery.md).

`deploy/kubernetes/` is review-ready, not approved. It uses restricted Pod
Security, non-root containers, read-only roots, dropped capabilities, resource
bounds, a migration Job, a retention CronJob, PDBs and default-deny network
policies. The local object-store backend requires a shared RWX volume because
both the API and worker mount it; the manifests fail rather than silently split
storage.
