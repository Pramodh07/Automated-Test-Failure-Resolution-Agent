# Runbook — Playwright timeout failures

Applies to failures whose first error type is `TimeoutError` or `TestTimeoutError`.

1. Confirm the failed locator is still present in the checked-out commit.
2. Compare the failed run's console and network evidence for a blocked request,
   authentication redirect or slow dependency.
3. Re-run the failing test once to distinguish a flaky timing failure from a
   deterministic regression.
4. If the failure is deterministic, inspect the component that owns the missing
   element before changing the test.
5. Escalate to a human reviewer when evidence is contradictory, when the failure
   touches authentication, payments or customer data, or when a flaky test cannot
   be reproduced.
