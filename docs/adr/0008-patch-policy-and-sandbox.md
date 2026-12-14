# ADR 0008 — Deterministic patch policy and disposable sandboxes

- **Status:** Accepted
- **Date:** 2026-12-09
- **Context:** Phase 6 lets the agent move from diagnosis to a proposed code
  change. A model may propose a patch, but a patch is a privileged operation in a
  regulated environment: it can change business logic, authentication, audit or
  payment behaviour. The system must not accept model-supplied shell commands,
  arbitrary file writes, weaken tests to make CI green, or apply changes to
  protected paths without human security review. The base commit must stay
  immutable and every applied change must be reproducible.
- **Decision:**
  1. Accept only a **structured plan plus a unified diff** over an authenticated
     endpoint. There is no shell, no `subprocess`, no arbitrary file API and no
     model-controlled command execution anywhere in the patch path.
  2. Parse the diff with a **strict, bounded, pure-Python parser**
     (`domain/unified_diff.py`): byte, file and line limits; UTF-8 and NUL
     rejection; no git extended headers or renames; `/dev/null` add/delete;
     hunk-header and line-count checks; safe repository-relative paths. Context
     and removed lines are verified against the pinned base copy before a write
     is attempted, so a stale or forged diff fails closed.
  3. Put the decision in a **deterministic, server-owned policy engine**
     (`domain/patch_policy.py`). The model-declared risk can only be raised,
     never lowered. The engine fails closed if the plan and diff disagree, the
     base commit does not match the execution, the repository is not allowlisted,
     the path allowlist is empty, or file/line limits are exceeded.
  4. Route protected paths to mandatory human security review and never apply
     them autonomously: authentication, authorization, IAM/identity, crypto/keys,
     payments/ledger/settlement/transactions/billing, fraud/AML/KYC, audit
     logging, retention/privacy/PII, secrets and certificates, infrastructure,
     CI/CD security config, deployment manifests and database migrations.
  5. Block test weakening outright: skipped or disabled tests, deleted test files,
     fewer assertions than before, and timeout increases without linked evidence
     are all `DENIED`. The agent may never make CI green by weakening the signal.
  6. Scan added lines for high-confidence secret material (private keys, cloud
     and SaaS tokens, JWTs, credential assignments, connection-string passwords).
     Only the rule name, path, line number and a hash of the match are retained;
     the secret itself is never persisted, logged or audited.
  7. Persist the exact diff as a content-addressed object and store its SHA-256
     hash, the structured plan, effective risk, policy reasons, protected
     categories and changed-file statistics in the `patches` row. Audit events
     record `patch.policy_evaluated`, `patch.blocked`, `patch.applied`,
     `patch.sandbox_rejected`, `sandbox.create_failed` and
     `sandbox.cleanup_failed`.
  8. Apply only in a **disposable sandbox** (`adapters/sandbox/local.py`): copy
     the immutable base workspace into a fresh process-owned directory, reject
     symlinks and binary sources, enforce per-file and total size limits, write
     through a temporary file plus atomic replace, and verify that the directory
     is gone after cleanup. The source workspace is mounted read-only and is
     never written to.
  9. Keep patch creation disabled by default. `PATCH_CREATION_ENABLED=true`
     requires a non-empty `PATCH_ALLOWED_PATHS` allowlist. The endpoint remains
     behind `API_AUTH_TOKEN`. A `REQUIRES_SECURITY_REVIEW` or `DENIED` outcome
     transitions the execution to `BLOCKED`; only an `ALLOWED` outcome enters
     `PATCHING`. Human review is always required and this phase never opens a PR,
     merges or deploys.
- **Consequences:** The model can propose a change without holding any execution
  authority. Every applied change is reproducible from a pinned base commit, a
  hashed diff and a verified sandbox lifecycle. Protected paths and test
  weakening cannot pass silently. Cleanup failure is surfaced as a quarantine
  error instead of being ignored. Some otherwise reasonable diffs are rejected
  (renames, binary files, extended git headers), which is an accepted cost of a
  small, auditable applier.
- **Alternatives rejected:** Running `git apply` or `patch` in a shell (arbitrary
  command execution and parser ambiguity); trusting the model's stated risk or
  file list (self-authorization); applying in-place in the repository workspace
  (irreversible and shared state); using a long-lived shared sandbox (cross-run
  contamination); storing raw secrets or full added lines in audit
  (becomes a secret store); allowing a `force` override for protected paths
  (removes the security gate); deleting tests or raising timeouts to reach green
  (corrupts the quality signal).
