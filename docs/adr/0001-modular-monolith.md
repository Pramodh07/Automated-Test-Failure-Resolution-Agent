# ADR 0001 — Start with a modular monolith

- **Status:** Accepted
- **Date:** 2026-12-05
- **Context:** The agent must integrate ingestion, durable workflow state,
  evidence storage, model calls, MCP tools, sandboxing, validation and PR
  creation in a regulated environment where auditability and least privilege
  matter more than early horizontal scale.
- **Decision:** Ship one deployable unit with strict internal module boundaries
  (`domain`, `application`, `ports`, `adapters`, `api`, `workers`). Do not
  introduce microservices, a multi-agent framework or a service mesh in the
  first release.
- **Consequences:** Lower operational surface, simpler transactions and audit
  correlation, and easier local reproducibility. Scaling isolation is achieved
  with separate worker deployments of the same codebase if needed. Splitting a
  service later requires a measured requirement and a documented migration.
- **Alternatives rejected:** Microservices (premature operational cost),
  serverless fan-out (weak long-running workflow control), multi-agent
  frameworks (non-deterministic control flow).
