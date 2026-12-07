# 验收

## Acceptance REL-01..07
- REL-01a: requested before/after crash and admitted after commit/before first dispatch; assert replan debit once, requested plan once, admitted delta plan 0, old generation dispatch 0, first intent clears state.
- REL-01b: old pending/admitted migration, dual flags, unknown unmarked REPLANNING, wrong-generation pass; assert migration or failed zero dispatch.
- REL-01c: rollback target old reader after stop/drain/stop-write/scan; requested/admitted/PAUSED/multi-attempt/NEEDS_USER_INPUT have safe converted/isolate behavior; no old dispatch or resume bypass.
- REL-02: intent before call, external-before-L1, record=None, zero evidence, L1-only, complete old snapshot seed, ambiguity. Assert physical vs internal counts, L1/L2 applicability, cursor, replan rejection/allowance.
- REL-03: five admission paths, web false/partial config, side-effect with valid key still rejected, scholar not wrongly blocked.
- REL-04a: CAS-1/2/3 separately, structured question_id and legacy single-round, rollback/post-commit crash, unique cancellation event and no calls.
- REL-04b: scan-first owner-null interrupted, scan-first interrupted with live owner, renew-first, takeover-then-expire, composite owner crash after cancellation; assert no CAS-2 on live owner, cancellation persists, final one cancellation event, zero dispatch.
- REL-05: owner fencing/renew race, atomic rollback vs historical split ledger, verifying repair success clears errors vs final failure VERIFICATION_FAILED, four-surface sanitized readback.
- REL-06: new required run forged records/admitted without pass; old phase-only/empty reporting/None brief_gate; valid legacy same-generation evidence.
- REL-07: refusal, transient incomplete failover, truncation/filter, emitted stream failure, EOF, unknown usage, queued cancellation; assert provider call counts and error semantics.

## DoD
- Commit 1 and Commit 2 local atomic commits, allowlist staging, no remote writes. Full .venv pytest tests -q, REL tests, scripts/evaluation_gate.py, git diff --check. Document online boundaries. If unrelated historical red tests exist, report separately; do not widen scope.

## Offline evidence

- Commit 1 `a8b0070` passed 56 gateway tests and 773 tests in the full suite. Commit 2 passed 813 tests in the full suite, including replan crash recovery, legacy settlement, cancellation races, and the post-commit SSE regression.
- The rollback drill used the code at `5a6878b` with an isolated SQLite database. The old reader could neither find, resume, nor claim any of the five incompatible runs held in the new reader's fixture database. The drill exercised isolation and left conversion for a separate validated procedure.
- Both phases passed `scripts/evaluation_gate.py`. The final run produced 1.0 for verified completion, first-pass completion, and citation validity across three deterministic cases.
- Four live integration tests were skipped in each full run. They cover Redis pub/sub, Redis Streams, Kafka, and PostgreSQL. Token usage metadata was checked at the response and recorder boundaries.
