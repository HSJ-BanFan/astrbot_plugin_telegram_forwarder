# Feature verification map

These references map user behavior to source and offline tests. Execute the full runner from the repository root as described in [SKILL.md](../SKILL.md).
Each page distinguishes synthetic assertions from behavior that requires real host or platform acceptance.

| Feature | Reference | Offline evidence |
| --- | --- | --- |
| Web administration and authorization | [Web and auth](web-admin-and-auth.md) | Real mock HTTP 401, redaction, static response, and unit tests |
| Source channels and destination inheritance | [Channels and targets](channels-and-targets.md) | Synthetic config and adapter tests |
| Filters, mergers, and fallback | [Filters and send fallback](filters-mergers-fallback.md) | Synthetic message and failed-send tests |
| Pending queue and circuit breaker | [Queue and circuit breaker](queue-and-circuit-breaker.md) | Temporary storage and deterministic sender tests |
| Login state machine | [Login states](login-state-machine.md) | Fake wrappers, temporary sessions, and cancellation tests |

Passing syntax checks cannot prove behavior. Passing mocks cannot prove live platform delivery or user UI acceptance.
Root `AGENTS.md` links the engineering entry points. Independent review, real AstrBot loading, real accounts, and production browser UI are outside this workflow.
