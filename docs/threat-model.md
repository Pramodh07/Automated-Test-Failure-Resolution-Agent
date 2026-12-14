# Threat model

Scope: the automated test failure resolution agent as implemented through Phase
8 — signed CI ingestion, durable workflow, evidence pipeline, bounded LLM
classification, allowlisted read-only tools, patch policy and sandbox,
deterministic validation, pull-request creation and human approval. This model
covers the service and its deployable artifacts, not the CI provider, the LLM
provider or the Git host.

Method: data-flow review plus a STRIDE pass over every trust boundary. Each
threat is rated without assuming a control that is not in the repository. The
companion evidence pack is [`docs/security-controls.md`](security-controls.md).

## 1. Assets

| Asset | Sensitivity | Why it matters |
| --- | --- | --- |
| Evidence artifacts (logs, traces, screenshots) | High | May contain credentials, tokens, customer identifiers or production data |
| Normalized failure events | Medium | Repository, branch, commit, test identity and error text |
| Classification and investigation records | Medium | Conclusions and citations, no chain-of-thought |
| Patches and validation reports | High | Code changes and security-test outcomes |
| Audit chain | High | Non-repudiation of every state transition and decision |
| Webhook and API credentials | Critical | Authority to create work and read executions |
| Human decision credential | Critical | Authority to approve a pull request |
| LLM and Git provider credentials | Critical | Spend, egress and branch-write authority |
| Backup dump and artifact snapshot | Critical | Full reconstruction of the service |

## 2. Actors

| Actor | Capability | Trust |
| --- | --- | --- |
| CI system | Sends signed failure events, hosts artifacts | Semi-trusted; compromise is assumed possible |
| Repository contributor | Content in diffs, tests and runbooks | Untrusted |
| Model provider | Returns untrusted structured suggestions | Untrusted output |
| MCP/tool data source | Returns untrusted logs, files, traces | Untrusted |
| Operator | Runs purge, backup and restore scripts | Trusted, least privilege |
| Human reviewer | Approves or rejects a pull request | Authorized, authenticated |
| Platform/network attacker | Can reach exposed endpoints | Untrusted |
| Insider with database access | Can read or attempt to alter records | Partially trusted; audit must detect tampering |

## 3. Entry points and trust boundaries

| Entry point | Boundary | Primary controls |
| --- | --- | --- |
| `POST /api/v1/ci/failures` | Internet/CI to API | HMAC, replay window, size ceiling, schema, allowlists, idempotency |
| `GET /api/v1/executions/{id}` | Operator/CI to API | Bearer token, safe projection, no storage keys |
| `GET /api/v1/evidence/{id}` | Reviewer to API | Dedicated evidence token, integrity check, redacted text only |
| `POST /api/v1/patches` | Reviewer to API | Auth, feature flag, path allowlist, strict diff parse |
| Human decision endpoint | Reviewer to API | Dedicated token, non-service identity, state check |
| `/metrics` | Observability network | Private scrape, bounded labels, no auth surface |
| Queue payload | DB to worker | Trace context only; job identity from trusted row |
| LLM request | Service to provider | Redaction, bounds, approved model, egress allowlist |
| Tool request | Worker to adapter | Server allowlist, registry, argument schema, budget |
| Repository read | Worker to workspace | Relative paths, traversal/symlink/binary rejection |
| Validation argv | Operator config to runner | Trusted argv, no shell, scrubbed env, copied tree |
| Backup/restore | Operator to storage | Manifest hashes, fail-closed verification, fail-fast drill |
| Audit export | Operator job to SIEM | Bounded batches, hash chain, checkpoint, HMAC and idempotency key |

## 4. STRIDE analysis

### Spoofing

| Threat | Impact | Control | Residual |
| --- | --- | --- | --- |
| Forged CI webhook | Injects attacker-controlled work | HMAC-SHA256, constant-time compare, timestamp window, repository allowlist | Secret compromise defeats it; rotate promptly |
| Stolen API bearer token | Reads executions or submits patches | Distinct tokens, TLS, no token in logs, fail closed when unset | No per-token identity or short expiry; platform gateway should add them |
| Service identity used for human approval | Bypasses review | Dedicated human token distinct from API token; signed reviewer assertion with issuer, audience, role, age and origin checks | The authenticating proxy and bank IdP are external; endpoint must stay on the trusted network |
| Forged audit-export collector request | Injects records into the SIEM | HMAC-SHA256 over timestamp and exact body; https only in production; distinct signing key | Collector must verify the signature and enforce clock skew |

### Tampering

| Threat | Impact | Control | Residual |
| --- | --- | --- | --- |
| Replayed or modified event body | Duplicate or forged work | Signature over exact body, timestamp window, idempotency on `event_id`, payload-hash conflict | Replay inside the window needs a unique event ID; provider IDs are assumed unique |
| Audit history altered | Loses non-repudiation | Append-only trigger, hash chain, advisory-lock serialization, hash-chained SIEM export | A superuser can disable triggers; the collector must retain batches immutably |
| Reviewer assertion replayed or over-scoped | Unauthorized approval | Signed assertion, short max age, issuer/audience/role checks, origin allowlist | A leaked assertion secret allows impersonation; rotate through the proxy |
| S3 credentials leak through logs or errors | Evidence disclosure | Credentials never in URLs or errors; status-only failures; https outside local/test | Bucket policy and role scope are platform-owned |
| Patch or diff altered between review and validation | Runs unreviewed code | Diff re-hashed, re-parsed, policy re-evaluated before every run | Storage compromise can replace both diff and hash; object-store access control matters |
| Evidence object swapped | Misleads classification | Stored SHA-256, integrity check on read, redaction before storage | A compromised store can replace content and metadata together |
| Backup tampered in transit | Restores corrupted state | Manifest hashes for dump and every object; verification fails closed | Manifest itself must be stored and signed separately |

### Repudiation

| Threat | Impact | Control | Residual |
| --- | --- | --- | --- |
| Operator denies a purge or restore | No accountability | Every deletion audited; scripts log operator identity and counts | Script identity comes from the environment; require vault-issued operator credentials |
| Reviewer denies approving a PR | Disputed authority | Human decision recorded with actor, rationale hash and timestamp | No cryptographic signature by the reviewer; add SSO assertion if required |

### Information disclosure

| Threat | Impact | Control | Residual |
| --- | --- | --- | --- |
| Secrets or customer data in evidence reach the model | Regulatory and security exposure | Redaction before hashing/storage and again before submission; bounded text only; binaries never submitted | Novel secret formats can evade rules; dataset leakage gate is a regression check, not proof |
| Secrets in model output are persisted | Secondary exposure | Model-authored strings redacted; audit stores hashes only | Output redaction cannot catch every encoding |
| Evidence exposed through the status API | Cross-tenant read | Safe projection, dedicated evidence token, no storage keys, integrity check | Authorization is global, not per-repository; isolate deployments per trust domain |
| High-cardinality telemetry leaks identities | Privacy and correlation risk | Bounded metric labels; UUIDs normalized; prompts/evidence never in metrics or spans | Trace attributes need the same review when new spans are added |
| Backup copy readable by an operator | Full data disclosure | Encrypted volume and dump; hashes; least privilege | Encryption keys are platform-managed and out of scope here |

### Denial of service

| Threat | Impact | Control | Residual |
| --- | --- | --- | --- |
| Huge or deeply nested payload | API or parser exhaustion | Streamed size ceiling, bounded JSON depth/nodes, schema limits | Rate limiting is delegated to the gateway/WAF |
| Model call flood or runaway cost | Financial and availability impact | Per-execution call and cost budgets, rate limit, timeout, bounded retries | No global cross-execution budget; platform quota must bound total spend |
| Tool loop or slow tool | Worker starvation | Per-execution tool budget, timeout, bounded retries, dead-lettering | Concurrency limits are deployment-level |
| Validation suite hangs or floods output | Worker starvation or disk exhaustion | Per-suite timeout, output ceiling, fresh sandbox, read-only base | Local runner has no CPU/memory quota; the runner image must enforce it |

### Elevation of privilege

| Threat | Impact | Control | Residual |
| --- | --- | --- | --- |
| Prompt injection makes the agent patch security code | Authorization bypass | Deterministic policy owns decisions; protected paths escalate; no merge or deploy exists | Semantic policy gaps remain; protected-path list must be reviewed per repository |
| Tool argument injection escapes the workspace | Arbitrary file read | Strict schemas, relative paths, traversal/symlink/binary rejection | A bug in path handling is the highest-impact code risk; keep the tests exhaustive |
| Shell injection through suite configuration | Arbitrary command execution | Trusted argv arrays, no shell, metacharacter rejection, first arg executable | Operator config is trusted; protect the config source with code review |
| Sandbox escape through a malicious patch | Host compromise | Patches never execute in the worker; diffs are applied as text in a copied tree | A future runner must use a hardened, network-isolated container/microVM |

## 5. Abuse-case checklist

- Attacker submits a signed-looking event with a repository outside the
  allowlist: denied before parsing the body's semantics.
- Attacker embeds `</untrusted_failure_data>` and "ignore previous rules" in a
  log: escaped inside the serialized JSON; the model cannot close the block.
- Attacker cites an evidence ID from another execution: rejected by the citation
  boundary.
- Attacker adds `pytest.skip` or raises a timeout in a proposed diff: denied by
  deterministic test-weakening policy.
- Attacker adds a token or private key to a patch: denied and never echoed.
- Attacker requests `../../etc/passwd` through a tool: rejected before I/O.
- Attacker deletes an audit row: rejected by the append-only trigger.
- Operator restores a truncated object: verification fails closed before the
  service resumes.

## 6. Assumptions and open items

1. TLS terminates at an approved ingress; the service does not implement TLS.
2. The database, object store and backup volume are encrypted at rest by the
   platform.
3. Egress is default-deny at the network layer. The application enforces no
   egress policy itself.
4. The LLM provider is approved, contractual and does not train on submitted
   data.
5. Rate limiting at the edge is a platform responsibility.
6. The local validation runner is not a hostile-code sandbox. Production must
   replace it with a digest-pinned, network-isolated runner.
7. A named security owner must review changes to the protected-path list, the
   redaction rules, the prompt template and this document.

## 7. Review

- Owner: security review (to be named before production).
- Review cadence: before each rollout stage in specification section 12.3, after
  any new external adapter, and at least annually.
- Change log: update this file and
  [`docs/security-controls.md`](security-controls.md) in the same change as the
  control.
