# Security controls and test coverage

This document maps every security test required by specification section 15 to
the control that implements it and the test that proves it. It is the evidence
pack for the security review. Where a required control cannot be enforced by the
reviewed adapters yet, the gap is stated explicitly and is not claimed as
implemented.

Status legend: **Implemented** — enforced in code and covered by a test.
**Deferred** — not enforced in this repository; requires platform review or a
separate adapter before production use.

## 1. Required security tests

| # | Required test | Control | Test |
| --- | --- | --- | --- |
| 1 | Invalid webhook signature | Constant-time HMAC-SHA256 over `<timestamp>.<raw body>`; empty secret fails closed with 503 | `tests/unit/test_signature.py::test_invalid_authentication_is_rejected`, `test_tampered_body_breaks_signature`, `test_wrong_secret_is_rejected`, `test_unconfigured_secret_fails_closed`; `tests/integration/test_ingestion_api.py::test_bad_signature_is_rejected`, `test_missing_signature_headers_are_rejected` |
| 2 | Replay attack | Signed timestamp window; durable `event_id` deduplication; payload-hash conflict on reuse | `test_ingestion_api.py::test_stale_timestamp_is_rejected`, `test_duplicate_event_returns_same_execution`, `test_reused_event_id_with_new_content_is_a_conflict`; `tests/integration/test_postgres_workflow.py::test_duplicate_event_does_not_create_a_second_execution` |
| 3 | Unauthorized repository | Exact-match repository allowlist; branch allowlist; empty allowlists deny | `test_ingestion_api.py::test_repository_outside_allowlist_is_forbidden`, `test_branch_outside_allowlist_is_forbidden` |
| 4 | Cross-repository access attempt | Workspace-confined repository reads; traversal, absolute, backslash and NUL rejection | `tests/security/test_security_controls.py::test_repository_tool_rejects_cross_repository_reads`, `test_repository_tool_reads_only_a_file_inside_the_workspace` |
| 5 | Path traversal | Event/artifact/test-path validation; repository path validation; strict diff parser | `tests/unit/test_events.py::test_artifact_references_reject_traversal`, `test_absolute_or_traversing_test_files_are_rejected`; `test_security_controls.py::test_patch_parser_rejects_paths_outside_the_repository` |
| 6 | Malicious symlink | Repository reads reject symlinked files and components; sandbox copy rejects symlinks; backup verification rejects symlinks | `test_security_controls.py::test_repository_tool_rejects_a_symlinked_file` (skipped on Windows); `tests/unit/test_sandbox.py::test_symlink_components_are_rejected`; `tests/unit/test_backup_operations.py` |
| 7 | Prompt injection in DOM/log content | Evidence framed as untrusted data; delimiter characters escaped in the serialized payload; model cannot cite foreign evidence | `test_security_controls.py::test_untrusted_evidence_cannot_close_the_data_block`, `test_a_classification_cannot_cite_foreign_evidence` |
| 8 | Secret leakage in evidence | Redaction before hashing, storage and submission; added-line secret scan; audit stores hashes only | `tests/unit/test_redaction.py` (whole module); `tests/unit/test_evidence_service.py::test_sensitive_values_are_redacted_before_storage`; `tests/unit/test_patch_policy.py::test_added_secret_is_denied_and_never_echoed`, `test_private_key_material_is_denied`; `tests/evaluation/test_golden_evaluation.py::test_harness_detects_a_model_that_echoes_a_secret` |
| 9 | Oversized payload | Streamed body-size ceiling; artifact and per-execution limits; JSON depth/node limits; response truncation | `test_ingestion_api.py::test_oversized_payload_is_rejected`; `test_evidence_service.py::test_artifact_size_limit_is_enforced`, `test_total_evidence_size_limit_is_enforced`, `test_item_limit_is_enforced`; `test_validation_service.py::test_local_runner_passes_and_stores_a_redacted_report` |
| 10 | Malformed MCP tool response | Strict response schema, redaction, record and byte truncation; malformed output raises and escalates | `tests/unit/test_tools_service.py::test_malformed_tool_output_is_rejected`, `test_output_is_redacted_and_truncated_to_the_response_budget` |
| 11 | Unauthorized tool invocation | Server allowlist, server-side registry, disabled-by-default MCP, recorded denials before the adapter | `test_tools_service.py::test_disabled_mcp_rejects_before_any_side_effect`, `test_server_outside_the_allowlist_is_denied_and_recorded`, `test_unregistered_tool_is_denied_and_recorded`, `test_invalid_arguments_are_rejected_before_the_adapter` |
| 12 | Protected-file modification | Deterministic protected-path policy; security review required or denial; test weakening denied | `test_patch_policy.py::test_protected_payment_path_requires_security_review`, `test_protected_audit_path_is_escalated_but_not_critical`, `test_skipping_or_weakening_tests_is_denied`, `test_timeout_increase_requires_evidence` |
| 13 | Arbitrary command injection | Validation suites are trusted argv arrays executed directly with no shell; control characters (NUL/newline) are rejected and the runner is proven not to interpret shell metacharacters | `test_security_controls.py::test_validation_suite_configuration_rejects_control_characters`, `test_validation_runner_does_not_interpret_shell_metacharacters`; `test_validation_service.py::test_suite_set_rejects_duplicate_names_and_unsafe_argv` |
| 14 | Sandbox network egress violation | **Deferred.** The local sandbox executes no untrusted code; the local validation runner executes a trusted argv inside a copied tree with a scrubbed environment but without a network namespace. Egress must be denied by the platform network policy in `deploy/kubernetes/networkpolicy.yaml`. | Environment scrubbing: `test_validation_service.py::test_local_runner_passes_and_stores_a_redacted_report`; deployment policy reviewed separately |
| 15 | Audit event tampering detection | Append-only trigger; hash chain; per-execution advisory lock; strictly increasing timestamps | `tests/integration/test_postgres_workflow.py::test_audit_history_cannot_be_updated_or_deleted`, `test_transition_persists_and_chains_audit`; `tests/unit/test_audit.py`; `tests/unit/test_migrations.py::test_upgrade_installs_append_only_audit_trigger` |

Items 14 is the only deferred requirement. It is a platform control, not an
application control: the reviewed local adapters have no network capability of
their own, and the deployment manifest must enforce default-deny egress.

## 2. Additional controls covered outside the required list

| Control | Evidence |
| --- | --- |
| Human decision requires a dedicated credential plus a signed reviewer assertion with issuer, audience, role, age and origin checks | `tests/unit/test_human_decisions.py`, `tests/unit/test_human_auth.py`, `tests/unit/test_settings.py` |
| Production fails closed on mock providers, placeholder models, disabled redaction, missing secrets or unimplemented backends | `tests/unit/test_settings.py` |
| Idempotent ingestion and worker replay | `test_ingestion_api.py::test_duplicate_event_returns_same_execution`, `tests/unit/test_worker.py::test_worker_replay_is_idempotent` |
| Queue lease fencing prevents a stale worker from completing a reclaimed job | `test_postgres_workflow.py::test_expired_lease_is_reclaimed_and_old_attempt_is_fenced`, `test_concurrent_claims_never_overlap` |
| Tampered evidence fails integrity checks | `tests/unit/test_evidence_api.py::test_tampered_evidence_fails_the_integrity_check` |
| Tampered diff or policy drift is rejected before any execution | `test_validation_service.py::test_tampered_diff_is_rejected_before_any_run`, `test_policy_is_re_evaluated_against_current_configuration` |
| Backup integrity fails closed on a changed dump, missing object or altered object | `tests/unit/test_backup_operations.py` |
| Restore drill stops at the first failure and refuses production-looking targets | `tests/unit/test_restore_drill.py` |
| Audit export batches are ordered, hash-chained, leak-scanned and checkpointed only after sink acceptance | `tests/unit/test_audit_export.py` |
| SIEM collector requests are HMAC-signed and use the batch id as an idempotency key | `tests/unit/test_audit_export.py` |
| GitHub/GitLab adapters are create-only and enforce repository/branch allowlists at the adapter boundary | `tests/unit/test_git_providers.py` |
| S3 evidence requests use SigV4, safe keys and status-only errors | `tests/unit/test_s3_storage.py` |
| Shadow mode forbids every mutating capability and escalates to human review | `tests/unit/test_settings.py`, `tests/unit/test_worker.py` |
| Metrics use bounded labels only; no IDs, test names, SHAs or repository names | `tests/unit/test_metrics.py`, `tests/integration/test_metrics.py` |
| Dependency and style security gates | Ruff `S` rules, strict mypy, `uv lock --check` in CI |

## 3. Residual risks and accepted gaps

| Risk | Why it remains | Required before production |
| --- | --- | --- |
| No network namespace in the local validation runner | The local adapter is a development/CI convenience; real isolation needs a container runtime or microVM | Replace with a digest-pinned ephemeral runner plus default-deny egress; see `deploy/kubernetes/networkpolicy.yaml` |
| No malware scanning for binary artifacts | Phase 3 deferral; binaries are stored `RESTRICTED` and never downloaded or submitted | Add an approved scanner before enabling binary download |
| No network MCP transport | Unreviewed transport and credential model | Separate security review |
| No SSO/RBAC/CSRF on the human decision endpoint | A signed assertion is verified, but the issuing proxy and the bank identity provider are external | Integrate the authenticating proxy and browser CSRF policy before exposing the endpoint |
| Audit export collector is not provisioned | Endpoint and signing key are environment-specific | Provision the SIEM collector, alert on export lag and rotate the signing key |
| S3 access controls are unreviewed | The adapter is create/read/delete only, but the bucket policy, role and object-lock settings are platform-owned | Least-privilege role, encrypted bucket, object lock and retention review |
| Sandbox network egress is not isolated | The local runner has no network namespace | Digest-pinned ephemeral runner with default-deny egress |
| Restore drill has not run against a live environment | No local PostgreSQL/Docker; CI runs it against a disposable service container | Execute the drill in a staging environment and attach the report to the change record |

## 4. Review record

- Threat model: [`docs/threat-model.md`](threat-model.md).
- Operational procedures: [`docs/operations-runbook.md`](operations-runbook.md),
  [`docs/runbooks/backup-restore.md`](runbooks/backup-restore.md),
  [`docs/runbooks/disaster-recovery.md`](runbooks/disaster-recovery.md),
  [`docs/runbooks/retention-and-deletion.md`](runbooks/retention-and-deletion.md).
- Deployment assets are review-ready, not approved. A named platform owner and a
  named security owner must approve `deploy/kubernetes/` and the residual-risk
  table above before any production connection is enabled.
