# ADR 0007 — Server-side MCP tool registry and bounded investigation

- **Status:** Accepted
- **Date:** 2026-12-08
- **Context:** Phase 5 introduces tool use. A model or workflow can request a
  tool call, but tool use is a privileged action in a regulated environment.
  Tool names, servers, arguments and output must not be controlled by the model.
  The system needs deterministic investigation value now without exposing shell,
  filesystem, browser, cloud or Git credentials, and without approving an
  unreviewed network MCP transport.
- **Decision:**
  1. Ship one approved **in-process local MCP adapter**
     (`MCP_CLIENT_BACKEND=local`). It never spawns a shell, opens a network
     socket or drives a user browser. Any other backend fails closed at startup.
  2. Keep the tool registry server-side in `domain/tools.py`. It contains exactly
     seven read-only tools under the `local` server: `playwright_snapshot`,
     `playwright_screenshot`, `log_search`, `trace_search`, `runbook_search`,
     `repo_read_file` and `repo_commit_info`. A tool that is not registered
     cannot be resolved or called.
  3. Put the security envelope in `application/tools.py`, not in adapters:
     MCP enablement, server allowlist, registry lookup, strict frozen
     `extra="forbid"` argument schemas, atomic per-execution call budget,
     timeout, bounded retries with backoff, output schema validation, redaction,
     response-size and record truncation, persistence and audit.
  4. Treat every tool result as untrusted data. Never execute or interpret it.
     Persist the caller identity, `arguments_hash`, `response_hash`, byte counts,
     duration, status and authorization decision — never argument or output
     content.
  5. Use a separate per-execution MCP budget (`executions.mcp_call_count`) and a
     `tool_invocations` row per allowed or denied call. The budget is reserved
     atomically with a conditional `UPDATE ... RETURNING`.
  6. Add a deterministic investigation use case: after a classification routes
     to `INVESTIGATING`, search collected redacted logs and approved local
     runbooks using the first failed test's error type. It is bounded, makes no
     model call and adds no autonomous action.
  7. Convert tool failure into an audited human-review escalation. Disabled MCP,
     denied authorization, invalid arguments, budget exhaustion, timeout,
     outage and malformed output are `ToolError` cases, not execution failures.
  8. Keep repository reads relative to an isolated workspace root, reject
     traversal, absolute paths, backslashes, NULs, symlinks and binary files, and
     cap read size. Runbook search is limited to approved text suffixes and
     bounded file count and size. Screenshot inspection returns metadata only,
     never image bytes; commit inspection reads the failed commit identity and
     collected commit-diff metadata, not arbitrary Git state. Trace search opens
     an approved archive in memory, skips encrypted, oversized, binary and
     malformed entries, and caps entry count and decompressed bytes.
- **Consequences:** Investigation gains useful, attributable evidence without
  granting code execution or network access. Every call is authorized,
  schema-validated, budgeted, redacted and audited. The local adapter is a
  deliberate placeholder for a reviewed MCP transport; the registry and service
  boundary let a future authenticated transport reuse the same controls. Tool
  outages degrade to human review rather than corrupting workflow state.
- **Alternatives rejected:** Letting the model name arbitrary tools or servers
  (unbounded authority); spawning a general MCP client over stdio/HTTP before
  transport and credential review (expands the attack surface); putting
  authorization or redaction in each adapter (inconsistent policy); storing raw
  tool arguments or output in audit (retains secrets and untrusted content);
  retrying indefinitely or failing the execution on tool outage (wastes budget
  and misstates the failure); exposing filesystem, shell, browser or Git
  credentials to the model (violates the safety model).
