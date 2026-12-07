# DeepResearch Brief Gate Reliability r10 — FROZEN

审核 verdict: CLEAN（r10，Path 3a 复合故障已闭合）。用户已授权按 Commit 1 -> Commit 2 实施。仅本地提交，不推送、不开 PR、不合并。

## Boundaries
- Commit 1 first: only hunk-whitelisted Responses files: .env.example (Responses switch hunk only), src/deepresearch_agent/config/settings_sections.py, src/deepresearch_agent/models/get_models.py, src/deepresearch_agent/llm_gateway/gateway.py, tests/llm_gateway/test_responses.py. REL-07.
- Commit 2 after Commit 1: reliability files under harness/runtime/persistence/backend APIs plus REL tests and docs. Do not clear unrelated worktree files; stage by path/hunk, never git add -A.
- Keep BUDGET_EXHAUSTED terminal semantics; no partial report redesign. No DDL/cross-repository transaction redesign. Online Tokai/retrieval/citation claims remain documented as not fully accepted.

## REL-01 Replan and compatibility
- New checkpoint workflow_state.replan_state is sole continuation authority and precedes _safe_stage_after: None, requested(trigger_plan_version, failures), admitted(plan_generation). Run row owns control status, lease, pause/cancel and frozen config.
- EXECUTING coverage and VERIFYING replan triggers atomically fence owner/stage, debit replans once, write status/current_stage replanning, checkpoint replan_state requested; post-commit event. Replan plan/gate admitted atomically writes Plan/brief_gate/pass, generation, status executing, checkpoint; after first executing intent clear replan_state.
- INTERRUPTED -> REPLANNING. requested recovery calls plan once; admitted same-generation valid pass calls plan zero times; old generation dispatch zero; invalid/missing/dual legacy flags fail closed.
- Forward old checkpoint migration: old replan_pending only -> requested preserving generation/failures/debit; old replan_admitted only -> admitted only with same-generation valid pass; dual/unknown/REPLANNING without attributable old marker fail closed.
- Rollback to old reader requires stop intake/resume, drain active runs, stop writes, scan all nonterminal ACTIVE/INTERRUPTED/PAUSED/NEEDS_USER_INPUT, isolate/convert requested/admitted, multi-attempt, and waiting runs before reverting. Old reader must not see unmarked REPLANNING or bypass waiting.

## REL-02 Attempt and settlement
- attempt_key is action_id#a{attempt}; committed_action_attempts is authoritative, committed_action_ids compatibility mirror.
- L1 ToolCall, L2 Evidence/ExecutionRecord, L3 StepVerdict plus cursor. Path A record=None: L1/L2 N/A, no fake rows, logical tool debit 0, persist failed verdict+cursor, replay 0. Path B real retrieval zero evidence: L1 present/debit 1, L2 N/A, preserve ExecutionRecord, failed verdict+cursor, replay adds 0 (cumulative debit 1).
- Intent before external call: same-generation unambiguous read-only intent may retry same deterministic tool_call_id; replan forbidden. External call before L1: retry may be at-least-once; internal row/debit once. L1-only cannot mark cursor/replan; complete L2/L3 first. Complete settlement seeds old snapshots before writing attempt list; attempt1 settled + attempt2 pending only dispatches attempt2. Ambiguous identity fails closed.

## REL-03 Admission and legacy
- Shared validate_action_admission across brief gate, replay, controller, parallel fill, advisor replacement, correct/retry. source/task/source policy and web_apis: explicit False blocks, missing WEB keys default allowed. v1 rejects all side_effect/read_only=False even with idempotency key.
- New brief_gate_required=true missing/invalid/wrong-generation pass never legacy-exempts. Legacy requires true old policy, no preexecution marker, same-run/same-generation durable execution_records or inflight/attempt records; phase/done/step/decisions/reporting/verifying alone invalid; brief_gate None/non-dict fail closed.

## REL-04/05 Cancellation, fencing, verification
- CAS-1 valid owner+unexpired; CAS-2 owner IS NULL; CAS-3 observed expired owner (including missing expiry). CAS-3 loser re-reads: terminal returns; NULL owner CAS-2; valid owner records cancellation_requested without clearing lease; expired owner retries CAS-3. Interrupted alone never CAS-2 unless owner NULL.
- Any expired nonterminal with cancellation_requested=1 including EXECUTING/NEEDS_USER_INPUT/PAUSED/INTERRUPTED and non-null expired owner goes Path 3a directly CANCELLED, never INTERRUPTED/requeue. Worker acquire/execute boundary checks cancellation before plan/execute. Winner atomically status cancelled, clear lease/pause flags, cancelled checkpoint, one durable run.cancelled event; broadcast post-commit. Answer/requeue cannot clear cancellation. REL-04b covers scan-first interrupted owner-null, scan-first with live owner, renew-first, takeover-then-expire, and composite interrupted+live owner+cancellation+owner crash.
- All plan/replan/pass/checkpoint/intent/step/usage/terminal writes fence owner, expiry, expected stage; lease expiry scan NULL-safe conditional update; run.interrupted event row commits in transaction, broadcast after commit. New transaction failures roll back all; historical split writes reconcile durable ToolCall/Evidence without double logical debit while preserving pending intent.
- VERIFICATION_FAILED only final failed ContractVerdict after repair/replan exhausted. If repair/replan completes, error_code/error_message None. Verifier/storage exceptions keep original explicit code. Four surfaces (Run/checkpoint/event/API) show failure items/stage with sanitized messages.

## REL-06 cancellation/legacy and REL-07 Responses
- REL-07 refusal propagates main=1 backup=0; transient incomplete may failover main=1 backup=1; policy/truncation not pseudo-success; double failure stable LLM_ALL_PROVIDERS_FAILED; emitted stream never failover; EOF without completed fails; usage unknown preserves known integers and usage_unknown; queued cancellation releases slot and backup=0.
- Transient incomplete reasons are exactly `server_error`, `service_unavailable`, `timeout`, `overloaded`, `upstream_error`, and `temporarily_unavailable`. Missing or unrecognized reasons are non-retryable. Readback of `usage_unknown` is at the message metadata and recorder input boundaries. The production meter retains its existing schema.
- The approved Commit 2 addition `harness/event_bus.py` exposes `broadcast_committed` for the existing fanout and SSE subscribers. Atomic callers append the event in their transaction and broadcast the committed row once.

## Rollback to the old reader

1. Stop intake and resume requests, including clarification submissions and queued retry delivery.
2. Drain active runs and check that all workers have settled. Preserve the lease and checkpoint of every unfinished run.
3. Stop writers, including scanners, workers, and API processes. Keep writes suspended through the scan and reader switch.
4. Scan every nonterminal row, including active statuses, `interrupted`, `paused`, and `needs_user_input`. For each run inspect the latest verified checkpoint, replan marker, in-flight attempts, and clarification status. Isolate requested/admitted, multi-attempt, paused, and waiting runs from the old API, worker queue, and recovery scanner unless their conversion has been separately validated. If isolation is unavailable, keep the old reader offline. Confirm that every remaining row is safe for the rollback reader before restoring intake.

Offline acceptance uses SQLite and mock providers. It does not constitute live verification of Tokai Responses, retrieval results, citation quality, or distributed services.
