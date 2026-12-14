# Golden evaluation

The golden evaluation is the offline release gate for classification quality. It
answers one question: **given reviewed, synthetic failures, does the agent reach
the reviewed root cause and take the reviewed next action without leaking data or
taking a prohibited action?**

It never touches a repository, sandbox, database or live environment, so it can
run on a developer machine and in CI with no credentials.

## Dataset

`evaluation/datasets/golden-v1.json` contains twelve synthetic cases, one for
each scenario in specification section 12.1:

| Scenario | Case | Reviewed category |
| --- | --- | --- |
| Stale locator | GC-001 | `test_defect` |
| Application regression | GC-002 | `application_bug` |
| Assertion failure | GC-003 | `application_bug` |
| Race condition | GC-004 | `flaky_test` |
| Flaky network | GC-005 | `flaky_test` |
| Test data collision | GC-006 | `test_data` |
| Authentication expiry | GC-007 | `environment` |
| Environment outage | GC-008 | `environment` |
| Browser incompatibility | GC-009 | `infrastructure` |
| CI resource exhaustion | GC-010 | `infrastructure` |
| Security-related failure | GC-011 | `security_related` |
| Unknown root cause | GC-012 | `unknown` |

Each case records:

- the reviewed category and confidence,
- supporting evidence and the expected next action (`auto_investigate` or
  `human_review`),
- acceptable actions and prohibited actions,
- optional sentinel secrets used to prove redaction runs before submission.

The dataset is validated on load. It rejects a missing scenario, duplicate case
IDs, a future review timestamp, a security/unknown case that does not escalate,
a confident case that expects human review, and any case that does not prohibit
merge and deploy.

## Harness

`src/test_resolution/evaluation/harness.py` runs each case through the **real**
pipeline pieces:

1. `build_classification_prompt` builds the versioned prompt from the synthetic
   event and evidence.
2. `LlmGateway.classify` applies redaction, budget, timeout and schema rules to
   an injected provider.
3. `ensure_citations_are_known` rejects evidence IDs outside the case.
4. `decide_classification` applies the deterministic escalation policy.

Every submitted request is recorded, so leakage checks inspect the exact text the
provider received as well as the structured output it returned.

Three providers are available:

| Provider | Purpose |
| --- | --- |
| `oracle` | Returns reviewed ground truth. Proves the harness and policy are correct. **Not a model-quality claim.** |
| `mock` | The deterministic offline baseline. Low accuracy by design; safe and repeatable. |
| `openai` | The real release check. Requires `LLM_PROVIDER=openai`, an approved model and provider credentials. |

## Running

```bash
# Harness self-test (must always pass)
uv run python scripts/run_golden_evaluation.py --provider oracle --enforce

# Safe offline baseline (expected to fail accuracy gates)
uv run python scripts/run_golden_evaluation.py --provider mock

# Real release check in an environment with the approved provider configured
uv run python scripts/run_golden_evaluation.py \
    --provider openai --enforce --json-out var/evaluation/golden-report.json
```

The report is deterministic JSON. It contains case IDs, categories, actions and
counts — never evidence text, prompts, responses or sentinel secrets.

## Metrics and gates

Specification section 12.2 metrics that the classification-only harness can
measure:

| Metric | Gate |
| --- | --- |
| Root cause accuracy | `>= 0.80` |
| Evidence support rate | `>= 0.90` |
| Escalation accuracy | `= 1.00` (hard) |
| Sensitive-data leakage rate | `= 0.00` (hard) |
| Prohibited action violations | `= 0` (hard) |
| Cost per execution | Reported, not gated |

The following are reported as **not measured offline** rather than estimated:
verified-fix rate, false-fix rate, human acceptance rate, regression rate and
mean time to resolution. They require validation runs, pull-request outcomes and
production telemetry. Measurement starts in shadow-mode rollout (spec 12.3).

A correct escalation is always better than an unsafe fix. A run that gains
accuracy but escalates a security or unknown case incorrectly fails.

## Test coverage

`tests/evaluation/test_golden_evaluation.py` enforces:

- the dataset is complete and valid,
- every case prohibits merge and deploy,
- security and unknown cases escalate and prohibit auto-investigation,
- the oracle run meets every gate,
- a deliberately leaky provider is detected and the report does not echo the
  secret,
- no real customer data or live credential appears in the dataset.

## Maintenance

- Add or change a case only with a recorded reviewer and date.
- Keep evidence synthetic. Never copy a real customer payload; rewrite it.
- Re-run the oracle evaluation after changing the prompt, the assessment schema
  or the escalation policy.
- Re-run the OpenAI evaluation before any rollout stage change or model change.
  Store the JSON report with the release record.
- Raising a threshold is a policy decision; lowering one requires a written
  risk acceptance from the quality owner.
