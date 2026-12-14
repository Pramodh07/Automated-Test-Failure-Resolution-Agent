# ADR 0009 — Deterministic validation, pull requests and human decisions

- **Status:** Accepted
- **Date:** 2026-12-10
- **Context:** Phase 7 turns an allowed patch into a reviewable pull request. In a
  regulated environment a passing test run is not proof of correctness: the
  suite plan itself can be weakened, a diff can drift after review, a report can
  leak secrets, and a retry can open duplicate pull requests. The agent must
  never merge, deploy, approve its own change or bypass branch protection. The
  validation and publication path therefore has to be server-owned,
  configuration-driven, reproducible and fully auditable, while leaving the final
  merge decision to a human.
- **Decision:**
  1. Treat the **suite plan as trusted operator configuration**, not model output.
     `VALIDATION_SUITES` is a JSON array of argv-only suites parsed by
     `domain/validation.py`. Shell strings are rejected, and startup fails unless
     a mandatory suite covers `unit_tests`, `previously_failing_test`,
     `regression` and `security`.
  2. **Re-verify before executing.** `application/validation.py` reloads the
     stored diff from object storage, checks it against the recorded SHA-256 and
     change set, re-parses it with the current limits, and re-runs
     `evaluate_patch_policy` against the current allowlists and branch. A patch
     that no longer matches never reaches a runner.
  3. **Execute only in an isolated, disposable sandbox.** The diff is re-applied
     to a fresh copy of the immutable base tree. `LocalValidationRunner` executes
     argv arrays without a shell, scrubs the environment to an allowlist, points
     `HOME`/`TEMP` at the sandbox, applies a per-suite timeout and output ceiling,
     redacts the report and stores it under a content-addressed key. Raw output is
     never returned to the caller.
  4. **Fail closed on any non-passing mandatory suite.** `FAILED`, `ERROR`,
     `INCONCLUSIVE`, `PENDING` and `RUNNING` all block publication. The aggregate
     `patches.validation_status` is server-computed from the mandatory suites; a
     non-passing result moves the execution to `NEEDS_HUMAN_REVIEW` and the PR
     endpoint refuses it. Attempts are bounded by `MAX_VALIDATION_RETRIES`.
  5. **Render the pull request deterministically.** `domain/pull_requests.py`
     builds the title and body from structured, redacted evidence: diff identity,
     validation table with commands and results, risk, protected categories,
     runner identity, remaining uncertainty and the mandatory human-review
     warning. No free-form model output is interpolated. Title and body are
     length-bounded and redacted, and the body hash is persisted.
  6. **Prevent duplicate pull requests.** The head branch is derived from the
     execution ID (`{PR_HEAD_BRANCH_PREFIX}/{execution_id}`) and the ledger
     enforces `UNIQUE (provider, repository, head_branch)`. The service checks
     the ledger and then the provider before creating; a retry reuses the
     existing pull request and audits `pull_request.reused`.
  7. **Keep only a mock source-control provider behind the port.** `GIT_PROVIDER`
     must be `mock` in this phase; GitHub/GitLab adapters fail closed until
     reviewed. `PR_CREATION_ENABLED=true` requires patch creation, validation, the
     mock provider and a non-empty `GIT_ALLOWED_REPOSITORIES` allowlist.
  8. **Require a dedicated human credential and a human identity.** Human
     decisions use `HUMAN_DECISION_TOKEN`, never the general API token, and an
     asserted `X-Human-Actor` identity that rejects agent, service, worker, CI and
     API-client prefixes. `approve`, `reject` and `close` are only accepted from
     `HUMAN_REVIEW`; they map to `APPROVED`, `CHANGES_REQUESTED` and `CLOSED`.
     The rationale is redacted, hashed and audited as a decision event.
  9. **Never merge or deploy.** An approval records the reviewer decision. It does
     not merge, push to a protected branch, alter branch protection, dismiss
     CODEOWNERS or skip required checks. Normal repository review remains the
     final control.
- **Consequences:** Publication is reproducible from a pinned base commit, a
  hashed diff, a deterministic suite plan and persisted reports. Validation
  cannot be silently weakened because the plan is operator-owned and must cover
  every mandatory gate. Duplicate PRs are structurally impossible. A compromised
  or buggy agent cannot approve its own change because the decision path requires
  a separate credential and a non-service identity. The mock provider and local
  runner mean the behaviour is exercised end-to-end without external network or
  Git credentials, at the cost of deferring real provider and remote-runner
  integration.
- **Alternatives rejected:** Letting the model choose commands or thresholds
  (self-grading); trusting a client-supplied pass/fail result (bypasses
  validation); reusing the general API token for human approval (collapses the
  agent/service boundary); accepting agent or service identities as reviewers
  (self-approval); deriving branches from timestamps or random values
  (duplicate PRs on retry); generating the PR body from model text
  (prompt-injection and unreviewable claims); merging or auto-approving after
  validation (removes the human decision); running suites in the source tree or
  a shared workspace (irreversible contamination).
