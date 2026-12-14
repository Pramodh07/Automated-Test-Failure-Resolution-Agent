# Automated Test Failure Resolution Agent

An auditable Python service that turns a **failed Playwright test run** into a
reviewable outcome:

1. ingest a signed CI event,
2. collect and redact the evidence,
3. classify a likely cause from that evidence,
4. optionally investigate with read-only tools,
5. propose a narrow patch and validate it in a disposable sandbox,
6. open a **draft** pull request,
7. hand the final decision to a human.

It is built for regulated environments (banking, insurance and other financial
systems). **It never merges, deploys or bypasses review.**

> [!IMPORTANT]
> This repository is a strong, tested foundation — not a production approval.
> Live SSO, SIEM, S3, GitHub/GitLab and staging restore validation, plus platform
> and security sign-off, are still required before production use.

---

## Contents

- [What this is, and what it is not](#what-this-is-and-what-it-is-not)
- [Who this helps, and what you get](#who-this-helps-and-what-you-get)
- [Tradeoffs and how to mitigate them](#tradeoffs-and-how-to-mitigate-them)
- [How it works](#how-it-works)
- [Quickstart](#quickstart)
- [Your first end-to-end failure](#your-first-end-to-end-failure)
- [Developer guide](#developer-guide)
- [Configuration](#configuration)
- [Deep dives](#deep-dives)
- [Security and compliance](#security-and-compliance)
- [Operations and deployment](#operations-and-deployment)
- [Quality gates and CI](#quality-gates-and-ci)
- [Data model and state machine](#data-model-and-state-machine)
- [Troubleshooting and FAQ](#troubleshooting-and-faq)
- [Glossary](#glossary)
- [Roadmap](#roadmap)

---

## What this is, and what it is not

### It is

- A **deterministic workflow engine**. Python owns state, retries, budgets,
  authorization and every transition.
- A **bounded decision-support system**. The LLM classifies a failure from
  redacted, citation-checked evidence. It does not own the workflow.
- **Human-gated by design**. A patch may be proposed automatically; a person
  still reviews and merges.
- **Evidence-first**. Every conclusion must cite collected evidence.
- **Auditable**. State changes, policy decisions, tool calls and model usage are
  recorded in an append-only audit chain.

### It is not

- An autonomous code changer, merger or deployer.
- A replacement for branch protection, CODEOWNERS or security review.
- A system with production data access. Evidence comes only from the
  authenticated CI artifact drop.
- A way to make CI green by weakening or deleting tests. Test-weakening changes
  are hard-denied.
- A compliance certificate. PCI DSS, SOC 2, ISO 27001, DORA, GDPR and
  institution-specific obligations need formal review.
- A system that trusts its inputs. Reports, logs, DOM text and runbooks are
  untrusted data and may contain prompt injection.

> [!NOTE]
> "Unknown" is a valid and safe result. If evidence is missing, contradictory,
> low-confidence or security-related, the execution escalates to a human.

---

## Who this helps, and what you get

This repository is useful even if you never connect it to a real repository. It
is a working reference for **bounded, auditable AI automation** in a regulated
environment.

### Who it is for

| If you are… | What you get |
| --- | --- |
| A developer on a flaky Playwright suite | A cited hypothesis, redacted evidence and an optional draft patch instead of hours in trace files |
| A QA or test owner | Consistent artifact capture before the CI environment disappears |
| A platform or SRE team | A retrying, observable workflow with real health checks, budgets and dead-letter handling |
| A security or compliance reviewer | Deny-by-default policy, append-only audit, draft-only Git access and a control-to-test map |
| An AI or platform engineer | A reference design for keeping a model inside a deterministic workflow |

### Advantages

1. **It saves triage time without handing over the keys.** The model can propose a
   cause or a patch; it cannot merge, deploy, approve itself or change workflow
   state.
2. **The output is defensible.** Evidence is validated, redacted and hashed
   before storage. Conclusions must cite evidence. Every decision is audited.
3. **It is safe to try.** Everything that can mutate a repository is off by
   default, the mock LLM never invents a diagnosis, and a fresh checkout cannot
   open a pull request.
4. **It is honest about uncertainty.** Low confidence, missing evidence,
   contradictions and security categories escalate instead of guessing.
5. **It is a real foundation, not a demo.** Migrations, contracts, fakes,
   security tests, golden evaluation, load tests, CI and runbooks are included
   and pass.
6. **It keeps infrastructure replaceable.** Storage, Git, LLM and queue adapters
   sit behind ports, so you can start local and move to S3, GitHub/GitLab or an
   approved model without rewriting the workflow.
7. **It supports incremental adoption.** Shadow mode classifies real failures
   without mutating anything; mutation features can then be enabled one at a
   time.
8. **It gives reviewers something concrete to approve.** Deployment manifests,
   residual risks and deferred controls are written down instead of implied.

### What one run leaves behind

- An `executions` row with a deterministic status and failure category.
- Redacted evidence with provenance, content hashes and an expiry date.
- A citation-checked classification, or a documented escalation to a human.
- Audit events with hashes and policy decisions — never raw prompts or secrets.
- Optionally: a policy-checked patch, sandbox result, validation report and a
  duplicate-safe draft pull request.
- Traces, bounded metrics and queue history for operators.

---

## Tradeoffs and how to mitigate them

This is engineering, not magic. The table below is the honest version of "what
will annoy you, and what to do about it".

| Tradeoff | What you will notice | How to mitigate it |
| --- | --- | --- |
| **Strict, fail-closed defaults** | Many features are off; empty allowlists deny everything; the default demo ends in `needs_human_review` | Follow the quickstart first, then enable capabilities in the rollout order below. A 503 or 403 usually names the missing control |
| **A human must approve code changes** | The system is not fully autonomous, and review capacity becomes the bottleneck | Use shadow mode to measure value first; route low-risk categories to a lighter review queue; keep model output as triage, not authority |
| **PostgreSQL is mandatory** | No SQLite shortcut; local work needs Docker or a database | Use `docker compose up -d db`; the same PostgreSQL service is used in CI. Do not add a SQLite fallback — the queue and audit guarantees rely on PostgreSQL |
| **Patches are narrow and structured** | It is not a general coding agent; large refactors and creative rewrites are rejected | Keep `MAX_PATCH_FILES`/`MAX_PATCH_LINES` small, allowlist paths, and let a human own anything outside the policy |
| **The local sandbox is not a hostile-code VM** | A trusted argv runs in a copied tree with a scrubbed environment, but without a network namespace or microVM | Only run operator-owned suites locally; before untrusted workloads, move validation to a digest-pinned ephemeral runner with default-deny egress |
| **No malware scanner for binary artifacts** | Binary traces and screenshots are stored `RESTRICTED` and are never submitted to the model | Add an approved scanner before enabling binary download; text evidence is still validated and redacted |
| **LLM calls cost money and can be slow or wrong** | Rate limits, timeouts, budgets and escalation paths exist for a reason | Keep per-execution call/cost budgets, use the mock provider for tests, validate changes against the golden dataset, and escalate low-confidence results |
| **Classification is probabilistic** | Some failures will be misclassified or end as `unknown` | Treat classifications as hypotheses, require citations and confidence, keep the human decision endpoint on, and grow the reviewed golden dataset |
| **Reviewer identity is an HMAC assertion, not full SSO** | You need an authenticating proxy to issue assertions; browser CSRF policy is external | Integrate the bank identity provider and CSRF policy before exposing the endpoint; keep `HUMAN_ALLOWED_ORIGINS` non-empty outside local/test |
| **Live integrations need credentials and review** | GitHub/GitLab can only open draft PRs/MRs; S3 and SIEM access is limited to the operations they need and fails closed when misconfigured | Start with `mock` providers, then add least-privilege tokens, HTTPS endpoints and a distinct signing key; run the staging restore drill |
| **Operations are part of the product** | Backups, retention, audit export, dashboards and DR need an owner | Use the supplied runbooks and restore script, schedule the drill, alert on export lag and rotate signing keys |
| **Schema changes are forward-only in production** | You cannot "just roll back" a deployed migration | Review generated SQL by hand, test both offline directions, and use expand/contract migrations |
| **It is not a compliance certificate** | Passing tests does not equal PCI DSS, SOC 2, ISO 27001 or DORA approval | Use the threat model and control map as evidence, and obtain named platform and security sign-off |
| **One modular monolith has limits** | A single deployable is simple, but sustained high volume needs measurement | Run the opt-in load/soak tests, watch queue latency and worker saturation, and split only with evidence |

### When this is a poor fit

- You need a fully autonomous bot that merges without review.
- Your tests are not Playwright/CI-artifact based, and you do not want to write
  an adapter.
- You cannot run PostgreSQL or provide a disposable sandbox for validation.
- You have no human reviewer available to own the final decision.
- You need certified compliance today rather than a control framework to review.

### Safe adoption path

| Stage | Enable | What it proves | Guardrail |
| --- | --- | --- | --- |
| 1. Local evaluation | Nothing beyond defaults | The stack runs and escalates safely | Mock LLM, no Git or patch calls |
| 2. Shadow mode | `SHADOW_MODE_ENABLED=true` | Classification quality on real failures | No patch, validation, PR or human decision |
| 3. Draft-PR rehearsal | Patch + validation + `GIT_PROVIDER=mock` | The full pipeline works end to end | Narrow path allowlist, operator-owned suites |
| 4. Real draft PRs | `github` or `gitlab` provider | Reviewers see evidence-backed changes | Draft only, branch protection and CODEOWNERS stay in force |
| 5. Production | Full stack plus platform controls | Operability, audit export and restore | SSO proxy, SIEM collector, S3 policy, staging drill, named approvals |

Start with [Quickstart](#quickstart), then read
[`docs/security-controls.md`](docs/security-controls.md) before enabling any
mutation feature.

---

## How it works

### The happy path

```mermaid
flowchart LR
    CI[CI job] -->|signed POST| API[FastAPI API]
    API --> DB[(PostgreSQL)]
    API --> Q[[queue_jobs outbox]]
    Q --> W[Worker]
    W --> DB
    W --> ART[CI artifact drop]
    W --> LLM[Approved LLM provider]
    W --> MCP[Read-only MCP tools]
    W --> OBJ[(Object storage)]
    W --> SB[Disposable sandbox]
    SB --> VAL[Validation suites]
    W --> GIT[Draft PR: GitHub / GitLab]
    GIT --> H[Human reviewer]
    H -->|approve or reject| API
    API -. traces / metrics .-> OBS[OTel / Prometheus]
    W -. traces / metrics .-> OBS
```

The API only accepts and records work. A separate worker does the long-running
steps, so an API restart never loses accepted jobs.

### Lifecycle at a glance

| Step | What happens | Main code | Visible state |
| --- | --- | --- | --- |
| 1. Ingest | Verify HMAC, timestamp, repository and branch allowlists; enforce idempotency | `api/routes/ingestion.py`, `application/ingestion.py` | `received` |
| 2. Validate | Re-check the event contract and policy | `domain/events.py`, `domain/policies.py` | `queued` or `rejected` |
| 3. Collect evidence | Read the authenticated artifact drop, validate, redact, hash, store | `application/evidence.py` | `collecting_evidence` |
| 4. Classify | Build a bounded prompt, call the LLM gateway, validate citations, route deterministically | `application/classification.py`, `application/llm_gateway.py` | `classifying` → `investigating` or `needs_human_review` |
| 5. Investigate (optional) | Run read-only tools under a budget and allowlist | `application/investigation.py`, `application/tools.py` | `investigating` |
| 6. Patch (opt-in) | Parse the diff, apply deterministic policy, apply to a disposable sandbox | `application/patching.py`, `domain/patch_policy.py` | `patch_planning` → `policy_check` → `patching` |
| 7. Validate (opt-in) | Re-verify the diff and policy, run operator-owned suites, redact reports | `application/validation.py` | `validating` |
| 8. Open a draft PR (opt-in) | Render a deterministic body and create at most one draft PR | `application/pull_requests.py` | `pr_ready` → `pr_created` |
| 9. Human decision (opt-in) | Verify a dedicated token plus a signed reviewer assertion | `application/decisions.py` | `human_review` → `approved` / `changes_requested` / `closed` |

The full set of states is in [Data model and state machine](#data-model-and-state-machine).

### The one rule to remember

> **Python decides. The model proposes. A human approves.**

Evidence can influence a classification, never a permission. The only component
that can approve a code change is the human decision endpoint, and even that
does not merge.

### Layers

| Layer | Responsibility | Rule |
| --- | --- | --- |
| `domain/` | Pure rules, value objects, state machine, policy, redaction | No web, database, MCP or LLM imports |
| `application/` | Use cases; orchestrates domain rules through ports | No infrastructure imports |
| `ports/` | Protocols the application depends on | Small, explicit interfaces |
| `adapters/` | PostgreSQL, queue, storage, LLM, MCP, sandbox, validation, Git | Implement ports; no workflow logic |
| `api/`, `workers/` | Thin entry points | Translate transport ↔ application calls |

This is a **modular monolith**: one deployable, clear boundaries, no distributed
services without a measured reason. See [docs/architecture.md](docs/architecture.md).

---

## Quickstart

Choose the path that fits what you want to do.

| I want to… | Use |
| --- | --- |
| Run tests in under two minutes, no database | [Path A](#path-a-tests-only-no-database) |
| See the whole system running with Docker | [Path B](#path-b-full-stack-with-docker-recommended-first-run) |
| Edit code with live reload | [Path C](#path-c-local-python--docker-database) |

### Prerequisites

- **Python 3.12** (the repo is pinned with `.python-version`)
- **[uv](https://docs.astral.sh/uv/)** for Python and dependency management
- **Docker Desktop** (or Docker Engine + Compose) for the full stack
- Optional: **GNU Make** via WSL or Git Bash. The important Make targets have
  plain `uv`/`docker` equivalents in this README.

```bash
uv --version
docker --version
docker compose version
```

> [!TIP]
> On Windows PowerShell, use `Copy-Item` instead of `cp`, and create directories
> with `New-Item -ItemType Directory -Force`. Examples are shown for both.

### Path A: tests only (no database)

This proves the checkout is healthy without Docker or PostgreSQL:

```bash
uv sync --frozen
uv run pytest tests/unit -q
uv run python scripts/run_golden_evaluation.py --provider oracle --enforce
```

Expected: the unit suite passes, and the golden evaluation ends with a PASS line.
Some tests are skipped on purpose (PostgreSQL, load, and symlink tests on
Windows). That is normal.

### Path B: full stack with Docker (recommended first run)

This starts PostgreSQL, applies migrations, then runs the API and worker
containers.

**1. Create your local environment file**

```powershell
Copy-Item .env.example .env   # skip if .env already exists
```

```bash
# macOS / Linux / Git Bash
cp .env.example .env
```

Open `.env` and set at least:

```dotenv
POSTGRES_PASSWORD=change-me-locally
CI_WEBHOOK_SECRET=local-test-secret
```

Keep the development defaults:

```dotenv
APP_ENV=local
LLM_PROVIDER=mock
GIT_PROVIDER=mock
GIT_ALLOWED_REPOSITORIES=bank/example-checkout
GIT_ALLOWED_BRANCHES=main,feature/*
```

> [!WARNING]
> Never commit `.env` or real credentials. `.env.example` contains development
> placeholders only.

**2. Create the mounted development directories**

```powershell
New-Item -ItemType Directory -Force var\artifacts, var\repository, var\sandboxes | Out-Null
Copy-Item examples\sanitized-playwright-report.json var\artifacts\artifact-7f3c-report -Force
```

```bash
mkdir -p var/artifacts var/repository var/sandboxes
cp examples/sanitized-playwright-report.json var/artifacts/artifact-7f3c-report
```

The directories are bind-mounted into the containers:

| Host path | Container path | Purpose |
| --- | --- | --- |
| `var/artifacts` | `/var/lib/test-resolution/artifacts` (read-only) | CI artifact drop |
| `var/repository` | `/var/lib/test-resolution/repository` (read-only) | Isolated repo workspace and sandbox base |
| `docs/runbooks` | `/var/lib/test-resolution/runbooks` (read-only, worker) | Approved runbook root |

Disposable sandboxes and stored evidence use the Docker named volumes
`sandboxstore` and `objectstore` in the container stack. When you run the
worker on the host (Path C), it uses `var/sandboxes` and `var/object-store`
instead.

**3. Start everything**

```bash
docker compose up --build -d
docker compose ps
```

The `migrate` service runs once and exits after `alembic upgrade head`. The
`app` and `worker` services start after it succeeds.

**4. Check health**

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health/live | ConvertTo-Json -Compress
Invoke-RestMethod http://127.0.0.1:8000/health/ready | ConvertTo-Json -Compress
```

```bash
curl -s http://127.0.0.1:8000/health/live
curl -s http://127.0.0.1:8000/health/ready
```

Expected: `{"status":"alive"}` and `{"status":"ready"}`. Readiness returns 503
while PostgreSQL is unavailable.

**5. Send a signed failure event**

```powershell
$env:CI_WEBHOOK_SECRET = "local-test-secret"
uv run python scripts/send_signed_event.py
```

```bash
CI_WEBHOOK_SECRET=local-test-secret uv run python scripts/send_signed_event.py
```

Expected response:

```json
{"execution_id":"...","status":"received","duplicate":false}
```

Send it again: the same `execution_id` comes back with `"duplicate":true`.

**6. Follow the execution**

Use the `execution_id` from the response:

```powershell
$id = "<execution_id>"
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/executions/$id"
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/executions/$id/evidence"
```

```bash
curl -s "http://127.0.0.1:8000/api/v1/executions/<execution_id>"
curl -s "http://127.0.0.1:8000/api/v1/executions/<execution_id>/evidence"
```

> [!IMPORTANT]
> With the defaults (`LLM_PROVIDER=mock`, `MCP_ENABLED=false`) the execution
> intentionally ends in **`needs_human_review`** with category **`unknown`**.
> The mock provider never invents a diagnosis. This is the safety behaviour
> working, not a bug.

**7. Stop the stack**

```bash
docker compose down          # keep data
docker compose down -v       # delete local volumes and start clean
```

Logs:

```bash
docker compose logs -f app
docker compose logs -f worker
```

### Path C: local Python + Docker database

Use this when you want `--reload`, a debugger or fast edit/test loops. If you
already started the full stack from Path B, stop it first with
`docker compose down` so ports 8000 and 9101 are free.

**1. Create your environment file and prepare the database**

```powershell
Copy-Item .env.example .env   # skip if .env already exists
docker compose up -d db
uv run alembic upgrade head
```

```bash
cp .env.example .env          # skip if .env already exists
docker compose up -d db
uv run alembic upgrade head
```

Then set the same two values used in Path B:

```dotenv
POSTGRES_PASSWORD=change-me-locally
CI_WEBHOOK_SECRET=local-test-secret
```

The host process reads `.env` automatically. `DATABASE_URL` must use the same
password as `POSTGRES_PASSWORD`; the committed example uses
`change-me-locally` for both. If you change one, change the other. Containers
build their URL from `POSTGRES_PASSWORD` automatically.

**2. Run the API**

Terminal 1:

```bash
uv run uvicorn test_resolution.main:app --reload --host 127.0.0.1 --port 8000
```

**3. Run the worker**

Terminal 2:

```bash
uv run python -m test_resolution.workers.execution_worker
```

The database listens on `127.0.0.1:5432`.

### Everyday commands

| Task | Command |
| --- | --- |
| Format | `uv run ruff format src tests scripts migrations` |
| Lint | `uv run ruff check src tests scripts migrations` |
| Types | `uv run mypy src tests scripts` |
| All tests | `uv run pytest` |
| One test file | `uv run pytest tests/unit/test_worker.py -q` |
| Coverage gate | `uv run pytest --cov=test_resolution --cov-report=term-missing --cov-fail-under=85` |
| Migrations | `uv run alembic upgrade head` |
| New migration | `uv run alembic revision --autogenerate -m "message"` |
| API only | `uv run uvicorn test_resolution.main:app --reload` |
| Worker only | `uv run python -m test_resolution.workers.execution_worker` |
| Golden evaluation | `uv run python scripts/run_golden_evaluation.py --provider oracle --enforce` |
| Manifest check | `uv run python scripts/check_deployment_manifests.py` |

`make help` lists the same tasks as shortcuts if GNU Make is available; the
commands above work without it.

---

## Your first end-to-end failure

This is the fastest way to understand the system. Follow one event from the CI
job to the database.

### What the CI job sends

```http
POST /api/v1/ci/failures
X-CI-Timestamp: 1767225600
X-CI-Signature: sha256=<hmac>
Content-Type: application/json
```

The signature is HMAC-SHA256 over `<timestamp>.<raw body>`. The body must match
the versioned `FailureEvent` contract. A minimal example is in
[`examples/failure-event.json`](examples/failure-event.json).

### What you should observe

1. **`202` with an execution ID.** The execution, failure event, genesis audit
   row and first queue job are committed in one transaction.
2. **`received` → `validating_event` → `queued`.** The worker claims the job
   using `FOR UPDATE SKIP LOCKED`.
3. **`collecting_evidence`.** The referenced artifact (`artifact-7f3c-report`) is
   read from the CI drop, validated, redacted, hashed and stored.
4. **`classifying`.** A bounded prompt is built, the mock provider returns an
   `unknown` assessment with citations, and the escalation policy routes to a
   human.
5. **`needs_human_review`.** The execution is safely parked. No patch, PR or
   merge happens.

### Useful queries

```bash
docker compose exec -T db psql -U app -d test_agent -c "select id, status, failure_category, confidence from executions order by created_at desc limit 5;"
docker compose exec -T db psql -U app -d test_agent -c "select action, actor_type, occurred_at from audit_events order by created_at desc limit 10;"
```

> [!NOTE]
> The exact schema evolves with reviewed migrations. Use `\d executions` in
> `psql` if a column name surprises you.

---

## Developer guide

### Golden rules

1. **Never weaken a safety control to make a test pass.** Do not skip tests,
   delete security tests, relax allowlists or raise timeouts.
2. **Keep the domain pure.** `domain/` must not import FastAPI, SQLAlchemy,
   httpx or provider SDKs.
3. **Depend on ports, not adapters.** `application/` receives protocols from
   `ports/`; `composition.py` chooses implementations.
4. **Fail closed.** Empty allowlists deny everything. Missing secrets disable
   the relevant endpoint. Unsupported backends stop startup.
5. **Audit the decision, not the secret.** Store hashes, reasons and metadata;
   never store raw prompts, diff bodies, tokens or evidence content in audit.
6. **Treat model output and evidence as untrusted.** Validate schema, citations,
   sizes and paths before use.
7. **Update the docs and tests with the code.** Configuration, runbooks and the
   security-control map are part of the change.

### Repository map

```text
src/test_resolution/
├── main.py                  # ASGI app factory and lifespan
├── composition.py           # builds the API/worker dependency graph
├── config/                  # typed settings, structured logging
├── domain/                  # pure rules: enums, events, state machine, redaction,
│                            #   signatures, policy, diff parsing, validation, PR rendering
├── ports/                   # protocols: store, queue, storage, LLM, MCP, sandbox,
│                            #   validation, git, audit export
├── application/             # use cases: ingestion, transitions, evidence, LLM gateway,
│                            #   classification, tools, investigation, patching,
│                            #   validation, pull requests, decisions
├── api/                     # middleware, dependencies, schemas, routes
├── adapters/
│   ├── database/            # SQLAlchemy models and stores
│   ├── queue/               # PostgreSQL transactional outbox
│   ├── storage/             # local volume + S3 SigV4
│   ├── artifacts/           # local CI artifact drop
│   ├── llm/                 # mock + OpenAI-compatible
│   ├── mcp/                 # in-process read-only adapter
│   ├── sandbox/             # disposable workspace with verified cleanup
│   ├── validation/          # argv-only local runner
│   ├── git/                 # mock + GitHub + GitLab (create-only)
│   └── playwright/          # bounded report parser
├── evaluation/              # golden dataset harness
├── operations/              # backup manifest, restore drill, SIEM export
├── observability/           # OTel tracing and Prometheus metrics
└── workers/                 # durable execution worker
migrations/versions/         # forward-only reviewed migrations
tests/{unit,integration,contract,security,evaluation,load}
scripts/                     # operator and developer helpers
deploy/{kubernetes,observability}
docs/                        # architecture, ADRs, threat model, runbooks
```

**Start here if you are new:**

1. [`docs/architecture.md`](docs/architecture.md) — the big picture.
2. [`docs/adr/0002-deterministic-orchestration.md`](docs/adr/0002-deterministic-orchestration.md) — why Python owns the workflow.
3. [`docs/adr/0008-patch-policy-and-sandbox.md`](docs/adr/0008-patch-policy-and-sandbox.md) — how patches are constrained.
4. [`docs/adr/0009-validation-and-pull-requests.md`](docs/adr/0009-validation-and-pull-requests.md) — validation and human review.
5. [`docs/security-controls.md`](docs/security-controls.md) — which test protects which control.

### Trace one failure through the code

| Order | File | What to look for |
| --- | --- | --- |
| 1 | `api/routes/ingestion.py` | signature check, request size, correlation ID |
| 2 | `application/ingestion.py` | idempotency, payload hash, transactional outbox write |
| 3 | `adapters/database/repositories.py` | execution, event, audit and job persistence |
| 4 | `workers/execution_worker.py` | job claiming, retries, dead-lettering, stage dispatch |
| 5 | `application/workflow.py` | `TransitionService.apply` and legal transitions |
| 6 | `application/evidence.py` | artifact resolution, validation, redaction, signatures |
| 7 | `application/classification.py` | prompt building, citation check, escalation policy |
| 8 | `application/llm_gateway.py` | budgets, rate limit, retries, provider call |
| 9 | `application/investigation.py` | deterministic tool use and inconclusive handling |
| 10 | `application/patching.py` | plan validation, diff parse, policy, sandbox |
| 11 | `application/validation.py` | diff re-verification, suites, report persistence |
| 12 | `application/pull_requests.py` | duplicate-safe draft PR creation |
| 13 | `application/decisions.py` | reviewer assertion, decision audit |

### Common development tasks

<details>
<summary><strong>Add a configuration setting</strong></summary>

1. Add the field to `src/test_resolution/config/settings.py`.
2. Add validation in `_enforce_security_invariants` if it affects safety.
3. Add it to `.env.example`.
4. Add it to the relevant section of this README.
5. Add a settings test in `tests/unit/test_settings.py`.
6. Wire it in `composition.py` only if an adapter needs it.
</details>

<details>
<summary><strong>Add an API endpoint</strong></summary>

1. Add request/response models under `api/schemas/`.
2. Add the route under `api/routes/`.
3. Use an existing dependency for auth (`require_api_token` or the evidence/human
   dependencies).
4. Call an application service; keep SQL and provider calls out of the route.
5. Add unit, integration and security tests.
6. Update the OpenAPI-facing documentation and this README if the endpoint is
   part of the public surface.
</details>

<details>
<summary><strong>Add an adapter</strong></summary>

1. Define or reuse a protocol in `ports/`.
2. Implement it in `adapters/`.
3. Select it in `composition.py`.
4. Provide an in-memory fake in `tests/support/`.
5. Add contract tests that run against both the fake and the real adapter.
6. Document the failure mode and residual risk.
</details>

<details>
<summary><strong>Change workflow behaviour</strong></summary>

1. Update `domain/state_machine.py` and its transition tests first.
2. Update `workers/execution_worker.py` dispatch and retry behaviour.
3. Update `application/workflow.py` and the relevant use case.
4. Add an audit action for any new decision.
5. Add an ADR if the change affects a safety boundary.
6. Run the full, security and golden-evaluation gates.
</details>

<details>
<summary><strong>Add a migration</strong></summary>

1. Change the SQLAlchemy model.
2. Run `uv run alembic revision --autogenerate -m "describe the change"`.
3. Review the generated SQL by hand; never trust autogenerate blindly.
4. Verify both directions offline:
   `uv run alembic upgrade head --sql` and
   `uv run alembic downgrade head:base --sql`.
5. Update the data-model notes in this README and `docs/architecture.md`.
</details>

### Test strategy

| Suite | What it proves | Command |
| --- | --- | --- |
| `tests/unit` | Pure rules, services with fakes, adapters in isolation | `uv run pytest tests/unit` |
| `tests/integration` | API + stores + worker through real wiring | `uv run pytest tests/integration` |
| `tests/contract` | Port contracts and adapter compatibility | `uv run pytest tests/contract` |
| `tests/security` | Required security controls and attack cases | `uv run pytest tests/security` |
| `tests/evaluation` | Golden-dataset harness and release gates | `uv run pytest tests/evaluation` |
| `tests/load` | Queue drain, stability and soak (opt-in) | `$env:RUN_LOAD_TESTS="1"; uv run pytest tests/load -m load` |
| PostgreSQL marker | `SKIP LOCKED`, leases, fencing, triggers, audit chain | `uv run pytest -m postgres` with `TEST_DATABASE_URL` |

The default run is offline; it uses deterministic fakes and a mock LLM provider.
The PostgreSQL suite is destructive and is skipped unless `TEST_DATABASE_URL`
points at a disposable database:

```powershell
docker compose exec -T db createdb -U app test_agent_test
$env:TEST_DATABASE_URL = "postgresql+asyncpg://app:change-me-locally@127.0.0.1:5432/test_agent_test"
uv run pytest -m postgres
```

> [!WARNING]
> Never point `TEST_DATABASE_URL` at a shared or production database. The suite
> truncates workflow tables.

### Debugging

- **Structured logs.** `LOG_LEVEL=DEBUG` and `JSON_LOGS=true` give machine-readable
  logs. Correlation IDs flow from HTTP to worker jobs.
- **Container logs.** `docker compose logs -f app worker`
- **Health.** `GET /health/live` (process) and `GET /health/ready` (database).
- **Metrics.** `GET /metrics` on the API (`404` when `METRICS_ENABLED=false`);
  the worker can expose a private listener with `WORKER_METRICS_ENABLED=true` at
  `127.0.0.1:9101`.
- **Database.** `docker compose exec -T db psql -U app -d test_agent`
- **Trace one execution.** Use the audit trail:
  `select action, actor_type, occurred_at from audit_events where execution_id = '<id>' order by created_at;`
- **Queue state.** `select stage, status, attempts, available_at from queue_jobs order by created_at desc;`

---

## Configuration

All settings are typed and validated at startup. The full list lives in
[`.env.example`](.env.example); this section covers what you actually need to
know.

> [!NOTE]
> The bundled `compose.yaml` is a safe local-development stack. It passes a
> subset of settings and pins patch, validation, PR and human-decision features
> to `false`. It does not pass S3, SIEM export, shadow mode or reviewer-assertion
> settings. To develop those paths, use [Path C](#path-c-local-python--docker-database)
> (the host process reads `.env` directly) or extend `compose.yaml` under both
> the `app` and `worker` services.

### Core settings

| Variable | Default | Why it matters |
| --- | --- | --- |
| `APP_ENV` | `local` | `local`/`test` are permissive; `staging`/`production` enforce every invariant |
| `DATABASE_URL` | `postgresql+asyncpg://app:app@localhost:5432/test_agent` | PostgreSQL is the only durable store; no SQLite fallback |
| `CI_WEBHOOK_SECRET` | empty | HMAC key for ingestion. Empty disables the endpoint with 503 |
| `API_AUTH_TOKEN` | empty | Bearer token for status reads; required outside local/test |
| `API_EVIDENCE_READ_TOKEN` | empty | Dedicated evidence reader; must differ from the API token outside local/test |
| `GIT_ALLOWED_REPOSITORIES` | empty | Exact `owner/repo` allowlist; empty denies everything |
| `GIT_ALLOWED_BRANCHES` | empty | Exact names or `prefix/*`; empty denies everything |
| `LLM_PROVIDER` | `mock` | `mock` or `openai`; mock never diagnoses and always escalates |
| `OBJECT_STORAGE_BACKEND` | `local` | `local` encrypted volume or reviewed `s3` |
| `QUEUE_BACKEND` | `local` | PostgreSQL transactional outbox; other backends fail closed |

> [!NOTE]
> On the host (Path C), `DATABASE_URL` is read from `.env` and must contain the
> same password as `POSTGRES_PASSWORD` in `compose.yaml`. Container services
> build `DATABASE_URL` from `POSTGRES_PASSWORD`, so they need no extra edit.
> On Windows, prefer `127.0.0.1` over `localhost`: resolving `localhost` can
> spend about two seconds on an IPv6 fallback and trip the short readiness
> timeout on the first probe.

### Feature flags

Everything that can mutate a repository is **off by default**.

| Flag | Default | Enables |
| --- | --- | --- |
| `PATCH_CREATION_ENABLED` | `false` | Patch submission; requires `PATCH_ALLOWED_PATHS` |
| `VALIDATION_ENABLED` | `false` | Validation endpoint; requires `VALIDATION_SUITES` |
| `PR_CREATION_ENABLED` | `false` | Draft PR creation; requires patch creation, validation and an allowlist |
| `HUMAN_DECISIONS_ENABLED` | `false` | Reviewer decision endpoint; requires a dedicated token |
| `MCP_ENABLED` | `false` | Read-only investigation tools; requires `MCP_ALLOWED_SERVERS` |
| `SHADOW_MODE_ENABLED` | `false` | Stage 1 rollout: classify only, never mutate |

### Fail-closed rules

Staging and production require all of the following:

- `REDACTION_ENABLED=true`
- non-empty `CI_WEBHOOK_SECRET`
- `API_AUTH_TOKEN`
- a **distinct** `API_EVIDENCE_READ_TOKEN`
- non-empty repository and branch allowlists
- an approved LLM provider and model (no `mock`, no placeholder name)
- `OTEL_TRACES_EXPORTER=otlp` with an HTTPS endpoint

When `HUMAN_DECISIONS_ENABLED=true`, staging/production also require a distinct
`HUMAN_DECISION_TOKEN`, `HUMAN_ASSERTION_SECRET` and a non-empty
`HUMAN_ALLOWED_ORIGINS`.

When `PR_CREATION_ENABLED=true`, startup also requires patch creation,
validation and a non-empty repository allowlist. `github`/`gitlab` additionally
require `GIT_API_TOKEN`; their base URL must be HTTPS outside local/test.

> [!TIP]
> If startup fails, read the validation message. It names the exact missing or
> unsafe setting. Do not "fix" it by weakening the control.

### Full reference

<details>
<summary><strong>Budgets and limits</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `MAX_WORKFLOW_DURATION_SECONDS` | 900 | Hard wall-clock bound per execution |
| `LLM_MAX_CALLS_PER_EXECUTION` | 8 | Model call budget |
| `LLM_MAX_COST_PER_EXECUTION` | 1.00 | Cost budget |
| `MAX_MCP_CALLS_PER_EXECUTION` | 20 | Tool call budget |
| `MAX_EVIDENCE_BYTES` | 20,000,000 | Per-artifact size ceiling |
| `MAX_EVIDENCE_BYTES_PER_EXECUTION` | 50,000,000 | Total evidence ceiling |
| `MAX_EVIDENCE_ITEMS_PER_EXECUTION` | 50 | Artifact count ceiling |
| `EVIDENCE_RETENTION_DAYS` | 30 | Artifact expiry horizon |
| `MAX_PATCH_FILES` | 5 | Patch breadth ceiling |
| `MAX_PATCH_LINES` | 300 | Patch size ceiling |
| `MAX_VALIDATION_RETRIES` | 1 | Bounded validation retries |
</details>

<details>
<summary><strong>Ingestion and queue controls</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `CI_WEBHOOK_SECRET` | empty | HMAC signing key; empty rejects every request with 503 |
| `CI_WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS` | 300 | Replay-window tolerance |
| `MAX_WEBHOOK_BYTES` | 1,000,000 | Request body ceiling (413 above) |
| `API_AUTH_TOKEN` | empty | Bearer token for status reads; required in staging/production |
| `GIT_ALLOWED_REPOSITORIES` | empty | Exact `owner/repo` allowlist; empty denies all |
| `GIT_ALLOWED_BRANCHES` | empty | Exact branch names or `prefix/*`; empty denies all |
| `QUEUE_LEASE_SECONDS` | 60 | Worker lease before a job is reclaimable |
| `QUEUE_MAX_ATTEMPTS` | 5 | Retry budget before dead-lettering |
| `QUEUE_RETRY_BASE_SECONDS` | 2.0 | Exponential backoff base |
| `QUEUE_BATCH_SIZE` | 10 | Jobs claimed per poll |
| `QUEUE_POLL_INTERVAL_SECONDS` | 1.0 | Idle worker poll interval |
</details>

<details>
<summary><strong>Evidence and storage controls</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `OBJECT_STORAGE_BACKEND` | `local` | `local` encrypted volume or reviewed `s3` |
| `OBJECT_STORAGE_ROOT` | `var/object-store` | Content-addressed evidence root |
| `S3_ENDPOINT_URL` | empty | S3-compatible endpoint; HTTPS outside local/test |
| `S3_BUCKET` | empty | Evidence bucket; valid lowercase bucket name |
| `S3_REGION` | `us-east-1` | SigV4 signing region |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | empty | Least-privilege credentials |
| `S3_FORCE_PATH_STYLE` | `true` | Path-style addressing for on-premise gateways |
| `S3_TIMEOUT_SECONDS` | 10 | Per-request timeout |
| `ARTIFACT_SOURCE_ROOT` | `var/artifacts` | Authenticated CI artifact drop |
| `API_EVIDENCE_READ_TOKEN` | empty | Dedicated evidence-reader token |
| `REDACTION_ENABLED` | `true` | Mandatory outside local/test |
</details>

<details>
<summary><strong>LLM controls</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_PROVIDER` | `mock` | `mock` or `openai`; `azure_openai` fails closed |
| `LLM_MODEL` | `approved-model-name` | Approved model; placeholder rejected in production |
| `LLM_API_KEY` | empty | Required for `openai`; inject from the secret manager |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible endpoint; HTTPS outside local/test |
| `LLM_TIMEOUT_SECONDS` | 30 | Per-attempt timeout |
| `LLM_MAX_ATTEMPTS` | 3 | Bounded transient retries |
| `LLM_MAX_REQUESTS_PER_MINUTE` | 60 | Sliding-window rate limit |
| `LLM_MAX_PROMPT_CHARS` | 60,000 | Prompt ceiling |
| `LLM_MAX_RESPONSE_CHARS` | 20,000 | Response ceiling |
| `LLM_MAX_EVIDENCE_ITEMS` | 20 | Evidence excerpts per classification |
| `LLM_MAX_EVIDENCE_CHARS_TOTAL` | 40,000 | Total evidence characters |
| `LLM_MIN_CONFIDENCE_FOR_INVESTIGATION` | 0.7 | Auto-investigation threshold |
| `LLM_MAX_CALLS_PER_EXECUTION` | 8 | Atomic call budget |
| `LLM_MAX_COST_PER_EXECUTION` | 1.00 | Atomic cost budget |
</details>

<details>
<summary><strong>MCP controls</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `MCP_ENABLED` | `false` | Enables the tool registry and investigation stage |
| `MCP_ALLOWED_SERVERS` | empty | Server allowlist; required when enabled |
| `MCP_CLIENT_BACKEND` | `local` | Only the approved in-process adapter |
| `MCP_TIMEOUT_SECONDS` | 10 | Per-call timeout |
| `MCP_MAX_RESPONSE_BYTES` | 256,000 | Redacted output ceiling |
| `MCP_MAX_RECORDS` | 50 | Record ceiling |
| `MCP_RETRY_ATTEMPTS` | 1 | Bounded transient retries |
| `MCP_RETRY_BASE_SECONDS` | 0.5 | Backoff base |
| `RUNBOOK_ROOT` | `docs/runbooks` | Approved runbook root |
| `REPOSITORY_WORKSPACE_ROOT` | `var/repository` | Isolated read-only repository workspace |
</details>

<details>
<summary><strong>Patch and sandbox controls</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `PATCH_CREATION_ENABLED` | `false` | Enables patch submission |
| `PATCH_ALLOWED_PATHS` | empty | Exact paths or `prefix/*`; required when enabled |
| `MAX_PATCH_BYTES` | 1,048,576 | Raw diff ceiling |
| `MAX_PATCH_FILES` | 5 | Changed-file ceiling |
| `MAX_PATCH_LINES` | 300 | Changed-line ceiling |
| `SANDBOX_BACKEND` | `local` | Only the approved disposable sandbox |
| `SANDBOX_ROOT` | `var/sandboxes` | Ephemeral workspace root |
| `SANDBOX_MAX_FILES` | 20,000 | Base-tree file ceiling |
| `SANDBOX_MAX_TOTAL_BYTES` | 200,000,000 | Base-tree byte ceiling |
| `SANDBOX_MAX_FILE_BYTES` | 5,000,000 | Per-file ceiling |
</details>

<details>
<summary><strong>Validation, PR and human-review controls</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `VALIDATION_ENABLED` | `false` | Enables validation |
| `VALIDATION_SUITES` | empty | JSON argv-only suite plan; must cover every mandatory gate |
| `VALIDATION_RUNNER_BACKEND` | `local` | Only the reviewed local runner |
| `VALIDATION_MAX_OUTPUT_BYTES` | 512,000 | Per-suite output ceiling |
| `VALIDATION_RUNNER_IMAGE_DIGEST` | empty | Pinned runner digest outside local/test |
| `PR_CREATION_ENABLED` | `false` | Enables draft PR creation |
| `GIT_PROVIDER` | `mock` | `mock`, `github` or `gitlab` |
| `GIT_API_BASE_URL` | provider default | REST base; HTTPS outside local/test |
| `GIT_API_TOKEN` | empty | Required for `github`/`gitlab` |
| `GIT_API_TIMEOUT_SECONDS` | 10 | Provider timeout |
| `PR_BASE_BRANCH` | `main` | Base branch |
| `PR_HEAD_BRANCH_PREFIX` | `agent/test-resolution` | Stable per-execution head prefix |
| `HUMAN_DECISIONS_ENABLED` | `false` | Enables the reviewer decision endpoint |
| `HUMAN_DECISION_TOKEN` | empty | Dedicated reviewer credential |
| `HUMAN_ASSERTION_SECRET` | empty | HMAC key for the signed reviewer assertion |
| `HUMAN_ASSERTION_ISSUER` / `HUMAN_ASSERTION_AUDIENCE` | proxy defaults | Assertion checks |
| `HUMAN_ASSERTION_MAX_AGE_SECONDS` | 300 | Maximum assertion age |
| `HUMAN_REQUIRED_ROLE` | `test-resolution-approver` | Required role |
| `HUMAN_ALLOWED_ORIGINS` | empty | Browser origin allowlist |
</details>

<details>
<summary><strong>Operations and rollout controls</strong></summary>

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUDIT_EXPORT_ENABLED` | `false` | Enables the operator audit-export job |
| `AUDIT_EXPORT_ENDPOINT` | empty | SIEM collector; HTTPS in production |
| `AUDIT_EXPORT_SIGNING_KEY` | empty | HMAC key for collector requests |
| `AUDIT_EXPORT_ALLOW_INSECURE_HTTP` | `false` | Explicit local-only exception |
| `AUDIT_EXPORT_BATCH_SIZE` | 200 | Records per batch (max 1,000) |
| `AUDIT_EXPORT_MAX_BATCHES` | 20 | Batches per run |
| `SHADOW_MODE_ENABLED` | `false` | Classify only; mutually exclusive with mutation |
| `WORKER_METRICS_ENABLED` | `false` | Private worker metrics listener |
| `WORKER_METRICS_HOST` / `WORKER_METRICS_PORT` | `127.0.0.1` / `9101` | Worker scrape address |
</details>

---

## Deep dives

These sections explain **why** the safeguards exist. You do not need to read
them on day one, but read the one you are changing.

### Evidence pipeline

The worker collects only artifacts named by the normalized event:

1. **Resolve opaque references.** URLs, absolute paths, traversal and backslashes
   are rejected. The local adapter reads an authenticated CI drop.
2. **Validate before storing.** Byte limits, UTF-8/JSON checks, magic bytes, MIME
   allowlist and bounded JSON depth. Invalid artifacts fail closed and are audited.
3. **Redact before hashing and storage.** Credentials, headers, JWTs, cloud
   tokens, database URLs, card numbers, SSNs, account numbers and emails become
   stable `[REDACTED:rule]` markers. Binary traces/screenshots are `RESTRICTED`
   and never served as text.
4. **Store content-addressed objects.** PostgreSQL holds provenance, MIME type,
   size, redaction state, classification, expiry and the content hash. Replayed
   collection is idempotent.
5. **Generate a failure signature.** Dynamic UUIDs, timestamps and long numbers
   are normalized; a SHA-256 digest and safe metadata support historical
   comparison.
6. **Serve authorized metadata and redacted text.** Text is served after an
   integrity check with `no-store`, `nosniff` and a sandbox CSP. Expired evidence
   is `410`, binary content is `415`, an integrity mismatch is `503`.

Malware scanning is **not** implemented. Binary artifacts must not be downloaded
or submitted to a model until an approved scanner exists.

Retention is enforced by `expires_at` plus an audited purge job:

```bash
uv run python scripts/purge_expired_evidence.py
```

### Classification

1. Load only redacted, unexpired text evidence, with item and character bounds.
2. Redact again, then wrap evidence as **untrusted data** in a versioned prompt
   (`classification.v1`).
3. Enforce prompt size, rate limit, timeout, bounded retries and atomic
   per-execution call/cost budgets. Audit records hashes, tokens, cost and model
   identity only — never prompt or response text.
4. Validate the structured response and reject citations to evidence that does
   not belong to the execution.
5. Redact model-authored strings before persistence.
6. Route deterministically: only a non-security, non-unknown, evidence-citing,
   sufficiently confident assessment proceeds to `INVESTIGATING`. Everything
   else escalates.

### MCP tooling and investigation

One approved **in-process local adapter** is implemented; network MCP transports
fail closed. Exactly seven read-only tools exist under the `local` server:
`playwright_snapshot`, `playwright_screenshot`, `log_search`, `trace_search`,
`runbook_search`, `repo_read_file` and `repo_commit_info`.

- The registry is server-side; the model cannot choose a server or bypass it.
- Arguments are frozen Pydantic models with `extra="forbid"` and path safety.
- Calls are budgeted, timed out, retried only on transient errors, redacted and
  truncated.
- Output is untrusted and never executed.
- `tool_invocations` stores argument/response hashes and metadata, not content.
- Any denial, outage, timeout or malformed output is audited as inconclusive and
  escalates.
- The adapter reads only redacted, unexpired, integrity-checked text; it rejects
  traversal, absolute paths, backslashes, NULs, symlinks and binaries.

Investigation is deterministic: it searches collected logs and approved runbooks
using the first failed test's error type. It makes no model call and performs no
patch or Git action.

### Patch planning and sandbox

Patch creation is disabled by default. When enabled, an authenticated client
submits a **structured plan plus a unified diff**; the model never gets a shell,
file-write API or command choice.

- The plan is validated before the diff is parsed; the server can only raise its
  declared risk.
- The diff parser enforces byte/file/line limits and rejects NULs, invalid UTF-8,
  binaries, git extended headers, renames and unsafe paths. Context and removed
  lines must match the pinned base tree.
- Policy decides the outcome in `domain/patch_policy.py`: repository/branch/path
  allowlists, base commit, file list, size limits, test weakening and secrets.
- Protected areas (auth, IAM, crypto, payments, ledger, fraud, audit, privacy,
  infra, CI/CD, migrations) route to `BLOCKED` for security review.
- Test weakening is denied: skipped tests, deleted test files, fewer assertions,
  or timeout increases without linked evidence.
- Secrets are denied and redacted; only the rule, path, line and match hash are
  kept.
- The diff is applied to a fresh copy of the immutable base under `SANDBOX_ROOT`;
  cleanup is verified and audited.

### Validation and pull requests

Validation and PR creation are disabled by default. The client never chooses a
command, threshold or verdict.

- `VALIDATION_SUITES` is argv-only JSON and must cover `unit_tests`,
  `previously_failing_test`, `regression` and `security`.
- The stored diff is re-hashed, re-parsed and re-policy-checked before every run.
- Each suite runs in a fresh sandbox with a scrubbed environment, per-suite
  timeout and output ceiling; reports are redacted and content-addressed.
- Mandatory failures (`FAILED`, `ERROR`, `INCONCLUSIVE`, `PENDING`, `RUNNING`)
  block the PR.
- The PR title/body is rendered in Python from structured redacted evidence.
- The head branch is derived from the execution ID; a unique ledger constraint
  prevents duplicate PRs.
- `approve` records a decision and moves to `APPROVED`; it does **not** merge.
  Branch protection and CODEOWNERS remain in force.

### Shadow mode

`SHADOW_MODE_ENABLED=true` is the approved Stage 1 rollout. It runs ingestion,
evidence collection and classification against real failures, records
`shadow.classification_recorded`, and escalates to human review. It cannot patch,
validate, open a PR or record a human decision.

### Audit export and restore

- **Audit export** reads a `(created_at, id)` cursor and writes bounded,
  hash-chained batches to JSONL or an HMAC-signed HTTPS collector. The checkpoint
  is saved only after the sink accepts a batch. A crash can duplicate one batch;
  the collector deduplicates on the batch id.
- **Restore drill** runs a fixed fail-fast sequence against a disposable
  database, verifies the dump and objects against the manifest, applies
  migrations and checks health. It refuses production-looking targets.

See [`docs/operations-runbook.md`](docs/operations-runbook.md) and
[`docs/runbooks/backup-restore.md`](docs/runbooks/backup-restore.md).

---

## Security and compliance

The full threat model is in [`docs/threat-model.md`](docs/threat-model.md). The
control-to-test map and residual risks are in
[`docs/security-controls.md`](docs/security-controls.md).

| Control | Implementation |
| --- | --- |
| Webhook authenticity | HMAC-SHA256 over timestamp + exact body, constant-time compare, replay window |
| Idempotency | Unique `event_id`; a different payload for the same ID is `409 Conflict` |
| Authorization | Separate API, evidence-reader, human-decision and Git credentials |
| Human identity | Signed reviewer assertion with issuer, audience, role, age and origin checks |
| Untrusted model/evidence | Versioned prompts, schema validation, citation checks, redaction, size bounds |
| Least capability | No merge/deploy call, create-only draft PRs, read-only MCP tools, disposable sandbox |
| Audit integrity | Append-only trigger, per-execution hash chain, advisory-lock serialization |
| External audit | Hash-chained SIEM batches with checkpoint and idempotency key |
| Fail closed | Empty allowlists deny all; missing secrets disable endpoints; unknown backends stop startup |

> [!WARNING]
> Deployment manifests under `deploy/kubernetes/` are review-ready, not approved.
> A named platform owner and security owner must review them, along with the
> residual-risk table, before any production connection.

---

## Operations and deployment

Start with [`docs/operations-runbook.md`](docs/operations-runbook.md). The
specialised runbooks are:

- [Backup and restore](docs/runbooks/backup-restore.md)
- [Disaster recovery](docs/runbooks/disaster-recovery.md)
- [Retention and deletion](docs/runbooks/retention-and-deletion.md)
- [Playwright timeouts](docs/runbooks/playwright-timeouts.md)
- [Observability](docs/observability.md)

| Task | Command |
| --- | --- |
| Build a backup manifest | `uv run python scripts/build_backup_manifest.py --database-dump <dump> --object-root <root> --out <manifest>` |
| Verify a backup | `uv run python scripts/verify_backup.py --manifest <manifest> --database-dump <dump> --object-root <root>` |
| Restore drill | `uv run python scripts/run_restore_drill.py --database-url <disposable> --dump <dump> --manifest <manifest> --object-root <root> --snapshot-dir <dir> --confirm-disposable` |
| Export audit events | `uv run python scripts/export_audit_events.py --checkpoint <file> --endpoint <url> --confirm` (or `--jsonl-out <file>`) |
| Purge expired evidence | `uv run python scripts/purge_expired_evidence.py` |

The Kubernetes assets assume a `local` object store with an encrypted
`ReadWriteMany` volume, default-deny network policy, non-root containers, a
read-only root filesystem and pinned image digests. See
[`deploy/kubernetes/`](deploy/kubernetes/) and
[`docs/architecture.md`](docs/architecture.md).

---

## Quality gates and CI

Run these before opening a pull request:

```bash
uv run ruff format --check src tests scripts migrations
uv run ruff check src tests scripts migrations
uv run mypy src tests scripts
uv run pytest --cov=test_resolution --cov-report=term-missing --cov-fail-under=85
uv run python scripts/run_golden_evaluation.py --provider oracle --enforce
uv run python scripts/check_deployment_manifests.py
```

GitHub Actions (`.github/workflows/ci.yml`) runs the same gates plus:

- a PostgreSQL service job (`pytest -m postgres` and a real dump/drop/restore
  drill through `scripts/run_restore_drill.py`),
- the required security-control suite,
- opt-in load/soak tests,
- a pinned container build with an SBOM and vulnerability scan.

Migration DDL is validated offline with `alembic upgrade head --sql` and
`alembic downgrade head:base --sql`, so schema review needs no live database.

> [!NOTE]
> Coverage is enforced at **85%**. The default offline run is
> **746 passed, 22 skipped**: 16 PostgreSQL tests (no `TEST_DATABASE_URL`),
> 3 opt-in load tests and 3 symlink tests on Windows. Run
> `uv run pytest -m postgres` against a disposable database to exercise all 16;
> they pass against the Docker PostgreSQL service.

---

## Data model and state machine

### Tables

| Table | Purpose | Key invariant |
| --- | --- | --- |
| `executions` | One workflow per accepted event | Status is changed only through the state machine |
| `failure_events` | Normalized CI event | `event_id` is globally unique |
| `evidence` | Artifact metadata | `(execution_id, kind, content_hash)` is unique |
| `agent_steps` | Durable step record | Stores conclusions and references, never reasoning |
| `tool_invocations` | Allowed and denied MCP calls | Hashes and metadata only, never content |
| `patches` | Plan, risk, policy, diff hash, sandbox lifecycle | Raw diff lives in object storage |
| `validation_runs` | One row per suite attempt | `(patch_id, suite_name, attempt)` is unique |
| `pull_requests` | Duplicate-safe PR ledger | `(provider, repository, head_branch)` is unique |
| `audit_events` | Tamper-evident audit | Trigger-enforced append-only, hash-chained |
| `queue_jobs` | Durable outbox | `FOR UPDATE SKIP LOCKED`, fencing token |

Design notes:

- Large artifacts live in encrypted object storage; the database stores opaque
  keys, hashes and redacted metadata only.
- `executions.failure_signature` stores a normalized digest, never a raw error.
- LLM and MCP counters are reserved atomically so a restart cannot exceed budget.
- Foreign keys default to `RESTRICT`; audit rows use `SET NULL` to survive
  execution purges.
- Enum values are stored as `VARCHAR` + `CHECK`, keeping migrations reversible.

### States

Twenty states are defined, from `RECEIVED` to `APPROVED` /
`CHANGES_REQUESTED` / `CLOSED`, plus `REJECTED`, `BLOCKED`,
`NEEDS_HUMAN_REVIEW` and `FAILED`. Illegal transitions raise
`IllegalStateTransitionError` before any side effect.

The safety-relevant idea is simple: a workflow can always move **towards** a
human, never past one without an explicit human decision.

---

## Troubleshooting and FAQ

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Ingestion returns `503` | `CI_WEBHOOK_SECRET` is empty | Set it in `.env` or the environment and restart |
| Event returns `401` | Signature or timestamp rejected | Recompute the HMAC over `<timestamp>.<raw body>`; check clock skew |
| Status read returns `401` | `API_AUTH_TOKEN` is configured but the caller sent a missing/wrong token | Send `Authorization: Bearer <token>`, or leave the token empty in local development |
| Evidence read returns `403` | A dedicated `API_EVIDENCE_READ_TOKEN` is configured and the caller used another token | Use the evidence-reader token |
| Event returns `400`/`403` | Invalid body, or repository/branch not allowlisted | Fix the payload or add the exact repo / branch pattern |
| Event returns `409` | Same `event_id`, different payload | Use a new event ID |
| Event stays `received` | Worker is not running | `docker compose ps`, then check worker logs |
| Execution ends `needs_human_review` | Mock provider, low confidence, unknown or security category | Expected; this is the safe path |
| Nothing appears in `var/artifacts` | Directory was not created before `docker compose up` | Create it and restart the stack |
| `alembic` cannot connect | Database not ready or wrong host | Wait for health; host uses `localhost`, containers use `db` |
| First readiness check returns `503`, then recovers | Database is still starting, or Windows spends ~2s on an IPv6 `localhost` fallback | Wait for the DB health check; use `127.0.0.1` in `DATABASE_URL` and retry |
| PostgreSQL tests are skipped | `TEST_DATABASE_URL` is unset | Point it at a disposable database |
| Load tests are skipped | Opt-in flag is off | Set `RUN_LOAD_TESTS=1` |
| `ModuleNotFoundError` | Dependencies are stale | `uv sync --frozen` |
| Port 5432 is in use | Another PostgreSQL is running | Stop it or change the compose port |

**Why does the default run never create a patch?**

Patch creation, validation, PR creation and human decisions are off by default.
The default LLM is also a mock that never diagnoses. This keeps a fresh checkout
safe.

**How do I see a successful autonomous path?**

Configure an approved LLM provider (`LLM_PROVIDER=openai`, model and key), enable
`MCP_ENABLED` with `MCP_ALLOWED_SERVERS=local`, then explicitly enable patch
creation, validation and PR creation with the required allowlists. Use a mock
Git provider first. Do not enable these in production without review.

**Why is the audit table append-only?**

Deleting or editing audit rows would destroy non-repudiation. The database
trigger rejects updates and deletes; the application also hash-chains each
execution's events.

**Can I use SQLite for local development?**

No. The production schema relies on PostgreSQL JSONB, triggers and
`FOR UPDATE SKIP LOCKED`. Use the Docker database.

**Does `approve` merge the pull request?**

No. It records a human decision and moves the execution to `APPROVED`. Merging
remains subject to branch protection and CODEOWNERS.

---

## Glossary

| Term | Meaning |
| --- | --- |
| **Execution** | One workflow instance created from one accepted CI failure event |
| **Failure event** | The versioned JSON contract a CI job signs and posts |
| **Evidence** | A redacted, validated artifact (report, log, trace, screenshot metadata) |
| **Failure signature** | A normalized SHA-256 digest used to compare similar failures |
| **Classification** | A bounded, citation-checked root-cause assessment |
| **Investigation** | Deterministic read-only tool use after a confident classification |
| **Patch plan** | Structured intent (files, tests, risk, prohibited changes) plus a unified diff |
| **Policy check** | Deterministic allow/deny decision made by Python, not the model |
| **Sandbox** | A disposable copy of the pinned base tree used to apply and validate a patch |
| **Validation suite** | An operator-owned argv-only test command with a mandatory gate |
| **Pull-request ledger** | The database record that makes PR creation duplicate-safe |
| **Human decision** | A reviewer's approve/reject/close action, authenticated separately |
| **Shadow mode** | Stage 1 rollout: classify real failures without mutating anything |
| **Outbox** | The `queue_jobs` table; jobs and workflow state commit atomically |
| **Port** | A protocol the application depends on |
| **Adapter** | A concrete implementation of a port (PostgreSQL, S3, GitHub, etc.) |
| **Golden evaluation** | An offline, reviewed dataset that scores classification and escalation quality |

---

## Roadmap

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Foundation: config, domain, state machine, database, health, tooling | Implemented |
| 2 | Signed ingestion, idempotency, durable queue, worker, audit | Implemented |
| 3 | Evidence collection, storage, redaction, signatures | Implemented |
| 4 | LLM gateway, structured classification, escalation | Implemented |
| 5 | MCP registry and read-only local tools | Implemented |
| 6 | Patch planning, policy, sandbox, secret scanning | Implemented |
| 7 | Validation suites, pull requests, human review | Implemented |
| 8 | Observability, golden evaluation, load/soak, threat model, backup/DR, manifests | Implemented (review-ready) |
| Hardening | CI enforcement, S3, GitHub/GitLab, SIEM export, restore drill, shadow mode | Implemented |
| Production | Live SSO/CSRF, approved S3/git/SIEM integration, staging restore drill, platform and security sign-off | **Not approved** |

Known deferred items are tracked honestly in
[`docs/security-controls.md`](docs/security-controls.md) and
[`docs/architecture.md`](docs/architecture.md).

---

## License

Proprietary. Internal use only.
