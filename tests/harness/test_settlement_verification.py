import json
import errno
import hashlib
import os
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, current_thread

from deepresearch_agent.persistence.repositories.trajectory import compact_task_id


def test_r29_compact_task_allocator_is_stable_and_bounded():
    first = compact_task_id("run-a", 3, 0)
    assert first == compact_task_id("run-a", 3, 0)
    assert first != compact_task_id("run-a", 4, 0)
    assert first != compact_task_id("run-b", 3, 0)
    assert len(first) <= 64



import pytest
from sqlalchemy import delete, event, select, update
from deepresearch_agent.agents.multi_agent.core.execution_record import ExecutionMetadata, ExecutionRecord
from deepresearch_agent.agents.multi_agent.core.plan_spec import (
    AcceptanceCriteria,
    PlanSpec,
    ProblemStatement,
    TaskGraph,
    TaskNode,
)
from deepresearch_agent.agents.multi_agent.core.rubric import build_task_rubric
from deepresearch_agent.harness.action_models import action_spec_from_task_node
from deepresearch_agent.harness.action_runner import ActionRunner, BatchAction
from deepresearch_agent.agents.multi_agent.core.state import PlanExecuteState
from deepresearch_agent.harness.coreact_state import (
    CoreActLoopState,
    ObservedUnknownBlocked,
    PendingAction,
    assert_no_observed_unknown_marker,
    loop_state_from_workflow_state,
)
from deepresearch_agent.harness.action_models import canonical_sha256
from deepresearch_agent.harness.errors import AppError, ErrorCode
from deepresearch_agent.harness.contracts import RunStatus
from deepresearch_agent.harness.budgets import BudgetLimits, BudgetManager
from deepresearch_agent.persistence.artifact_store import ArtifactStore, StoredArtifact
from deepresearch_agent.persistence.models import ArtifactModel, CheckpointModel, EvidenceModel, PlanModel, RunEventModel, RunModel, TaskModel, ToolCallModel
from deepresearch_agent.persistence.repositories.trajectory import CheckpointRepository
from deepresearch_agent.persistence.repositories.utils import json_text, utc_now_iso
from test_brief_gate import rig


def _provenance_action(task_id="prov-task"):
    task = TaskNode(task_id=task_id, task_type="web_search", source_mode="web", description="q", parameters={"query": "q"})
    rubric = build_task_rubric(task_id, description="q", source_mode="web", min_evidence=0)
    return BatchAction(spec=action_spec_from_task_node(task, rubric_id=rubric.rubric_id), task=task, rubric=rubric), PlanExecuteState(input="q", source_mode="web")


def _record(provenance, task_id="prov-task"):
    return ExecutionRecord(
        task_id=task_id, session_id="session", worker_type="test",
        inputs={}, tool_calls=[], evidence=[],
        metadata=ExecutionMetadata(worker_type="test", environment={"dispatch_provenance": provenance}),
    )


def test_observed_unknown_marker_round_trip_and_restart_barrier():
    fingerprint = canonical_sha256({"query": "q"})
    state = CoreActLoopState(
        observed_unknowns=[{
            "run_id": "run-1", "plan_generation": 1, "task_id": "task-1",
            "action_id": "action_task-1", "attempt": 2,
            "query_fingerprint": fingerprint, "reason": "transport unknown",
        }],
    )
    restored = loop_state_from_workflow_state({"coreact": state.model_dump(mode="json")})
    assert restored is not None
    assert restored.observed_unknowns[0].attempt == 2
    with pytest.raises(ObservedUnknownBlocked):
        assert_no_observed_unknown_marker({"coreact": state.model_dump(mode="json")}, "run-1")


def test_malformed_observed_unknown_marker_fails_closed():
    with pytest.raises(AppError) as exc:
        assert_no_observed_unknown_marker({"coreact": {"observed_unknowns": [{"run_id": "run-1"}]}}, "run-1")
    assert exc.value.code is ErrorCode.CONFIGURATION_INVALID


def test_pending_retry_copy_preserves_frozen_batch_and_verifier_contract():
    task = TaskNode(task_id="tg1_frozen001", task_type="web_search", source_mode="web",
                    description="before", parameters={"query": "before"})
    pending = PendingAction(
        task=task.model_dump(mode="json"), rubric={"rubric_id": "r1"}, attempt=1,
        plan_generation=1, batch_id="batch-1", batch_pos=2,
        batch_executed_queries=["web_search:earlier"], batch_prior_ledger_ids=["ev_prior"],
        verifier_policy={"mode": "deterministic", "verifier_version": "coreact_verifier_v1"},
    )
    retry_task = task.model_copy(deep=True)
    retry_task.parameters = {"query": "corrected"}
    retried = pending.retry_copy(
        task=retry_task.model_dump(mode="json"), rubric={"rubric_id": "r1"}, retry_reason="retry",
        guidance=None, pre_verification=None,
    )
    assert retried.attempt == 2
    assert retried.task["parameters"]["query"] == "corrected"
    assert retried.batch_id == pending.batch_id and retried.batch_pos == pending.batch_pos
    assert retried.batch_executed_queries == pending.batch_executed_queries
    assert retried.batch_prior_ledger_ids == pending.batch_prior_ledger_ids
    assert retried.verifier_policy == pending.verifier_policy


@pytest.mark.asyncio
async def test_real_runtime_restart_does_not_redispatch_observed_unknown(rig):
    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    loop = context.workflow_state.setdefault("coreact", {})
    loop["observed_unknowns"] = [{
        "run_id": rig.id, "plan_generation": context.plan_version,
        "task_id": "task-unknown", "action_id": "action_task-unknown", "attempt": 1,
        "query_fingerprint": canonical_sha256({"query": "unknown"}), "reason": "transport unknown",
    }]
    await runtime.checkpoints.save(context, "executing")
    before = rig.counts["tool"]
    resumed = await runtime.execute_run(rig.id)
    assert rig.counts["tool"] == before
    assert resumed.workflow_state["coreact"]["observed_unknowns"]


@pytest.mark.asyncio
async def test_unknown_dispatch_is_not_merged_verified_committed_or_corrected():
    action, state = _provenance_action()
    calls = {"verify": 0, "commit": 0, "correct": 0}

    def execute(_state, _task):
        return False, "transport_unknown", _record("unknown")

    async def verify(*_args):
        calls["verify"] += 1
        raise AssertionError("unknown attempts must not be verified")

    async def correct(*_args):
        calls["correct"] += 1
        raise AssertionError("unknown attempts must not trigger correction")

    async def commit(_action):
        calls["commit"] += 1

    runner = ActionRunner(execute_action=execute, max_parallel=1, max_concurrency=1, allowed_tools={"web_search"})
    outcomes = await runner.run_and_merge([action], shared_state=state, verify_fn=verify, correction_fn=correct, commit_fn=commit)

    assert outcomes[0].active.dispatch_provenance == "unknown"
    assert outcomes[0].verdict is None
    assert state.execution_records == []
    assert calls == {"verify": 0, "commit": 0, "correct": 0}


@pytest.mark.asyncio
async def test_initial_unknown_is_full_batch_barrier_but_preserves_ordered_markers():
    first, state = _provenance_action("first")
    second, _ = _provenance_action("second")
    third, _ = _provenance_action("third")
    calls = {"verify": 0, "record": 0, "commit": 0}

    def execute(_state, task):
        marker = "unknown" if task.task_id in {"second", "third"} else "execution_result"
        return marker == "execution_result", None if marker == "execution_result" else "lost", _record(marker, task.task_id)

    async def verify(*_args):
        calls["verify"] += 1
        return type("Verdict", (), {"passed": False})()

    async def commit(_action):
        calls["commit"] += 1

    def record_fn(_action, _attempt):
        calls["record"] += 1

    runner = ActionRunner(execute_action=execute, max_parallel=3, max_concurrency=3, allowed_tools={"web_search"})
    outcomes = await runner.run_and_merge(
        [first, second, third], shared_state=state, verify_fn=verify,
        commit_fn=commit, record_fn=record_fn,
    )

    assert [item.active.dispatch_provenance for item in outcomes] == ["execution_result", "unknown", "unknown"]
    assert all(item.verdict is None for item in outcomes)
    assert state.execution_records == []
    assert calls == {"verify": 0, "record": 0, "commit": 0}


@pytest.mark.asyncio
async def test_retry_unknown_stops_later_corrections_without_marker_side_effects():
    first, state = _provenance_action("first")
    second, _ = _provenance_action("second")
    attempts = {"first": 0, "second": 0}
    corrections = []
    records = []

    def execute(_state, task):
        attempts[task.task_id] += 1
        if task.task_id == "first" and attempts[task.task_id] == 2:
            return False, "retry_unknown", _record("unknown", task.task_id)
        return True, None, _record("execution_result", task.task_id)

    async def verify(action, _records, _queries):
        return type("Verdict", (), {"passed": False})()

    async def correction(action, _verdict, _error):
        corrections.append(action.task.task_id)
        retry, _ = _provenance_action(action.task.task_id)
        retry.task.attempt = 2
        return retry

    runner = ActionRunner(execute_action=execute, max_parallel=2, max_concurrency=2, allowed_tools={"web_search"})
    outcomes = await runner.run_and_merge(
        [first, second], shared_state=state, verify_fn=verify,
        correction_fn=correction, record_fn=lambda _a, attempt: records.append(attempt.dispatch_provenance),
    )

    assert corrections == ["first"]
    assert [attempt.dispatch_provenance for attempt in outcomes[0].attempts] == ["execution_result", "unknown"]
    assert outcomes[0].verdict is None
    assert records == ["execution_result", "execution_result"]


@pytest.mark.asyncio
async def test_provider_value_error_after_entry_is_unknown_with_real_executor_stack():
    from deepresearch_agent.agents.multi_agent.executor.retrieval_executor import RetrievalExecutor
    from deepresearch_agent.agents.multi_agent.executor.worker_coordinator import WorkerCoordinator
    from deepresearch_agent.harness.contracts import SourceMode

    class Provider:
        mode = SourceMode.WEB
        provider_name = "offline"

        async def search(self, *_args, **_kwargs):
            raise ValueError("provider-side transport/value failure")

    action, state = _provenance_action("provider-value-error")
    state.plan = PlanSpec(
        source_mode="web", problem_statement=ProblemStatement(original_query="q"),
        task_graph=TaskGraph(nodes=[action.task]), acceptance_criteria=AcceptanceCriteria(min_evidence_count=0),
    )
    coordinator = WorkerCoordinator(executors=[RetrievalExecutor(provider=Provider())])
    runner = ActionRunner(execute_action=coordinator.execute_action, max_parallel=1, max_concurrency=1, allowed_tools={"web_search"})
    verified = {"n": 0}

    async def verify(*_args):
        verified["n"] += 1

    outcomes = await runner.run_and_merge([action], shared_state=state, verify_fn=verify)
    assert outcomes[0].active.dispatch_provenance == "unknown"
    assert verified["n"] == 0
    assert state.execution_records == []


@pytest.mark.asyncio
async def test_unknown_checkpoint_fault_rolls_back_marker_without_settlement_side_effects(rig, monkeypatch):
    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    owner = "unknown-checkpoint-owner"
    assert await rig.runs.acquire_lease(rig.id, owner)

    before_context = context.model_copy(deep=True)
    before_counts = {}
    for model in (CheckpointModel, RunEventModel, ToolCallModel, EvidenceModel):
        async with rig.db.sessions() as session:
            before_counts[model] = len(list((await session.scalars(
                select(model).where(model.run_id == rig.id),
            )).all()))

    class Driver:
        def snapshot(self):
            return {
                "coreact": {
                    "observed_unknowns": [{"reason": "DISPATCH_OUTCOME_UNKNOWN"}],
                    "pending_batch": [{"task": {"task_id": "unknown"}}],
                },
            }

    original_save = CheckpointRepository.save_in_transaction

    async def fail_after_insert(session, run_id, stage, state):
        await original_save(session, run_id, stage, state)
        raise RuntimeError("injected checkpoint failure")

    monkeypatch.setattr(CheckpointRepository, "save_in_transaction", fail_after_insert)
    checkpoint = runtime._make_unknown_checkpoint(context, owner=owner)
    with pytest.raises(RuntimeError, match="injected checkpoint failure"):
        await checkpoint(Driver(), before_context.workflow_state)

    assert context.model_dump(mode="json") == before_context.model_dump(mode="json")
    for model, count in before_counts.items():
        async with rig.db.sessions() as session:
            assert len(list((await session.scalars(
                select(model).where(model.run_id == rig.id),
            )).all())) == count
    latest = await runtime.checkpoints.repository.latest(rig.id)
    assert latest is None or "DISPATCH_OUTCOME_UNKNOWN" not in latest.state_json


async def _prepare_l1_preflight(rig, *, pending_attempt=1, pending_generation=1,
                                row_args=None, row_tool="web_search", row_source="web",
                                row_status="completed", row_attempt=None, row_call_id=None, task_query="query",
                                verifier_policy="default", insert_l1=True):
    from types import SimpleNamespace
    from deepresearch_agent.harness.runtime_persistence import RuntimePersistMixin

    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    context.plan_version = 1
    task = TaskNode(task_id="tg1_l1proof", task_type="web_search", source_mode="web",
                    description=task_query, parameters={"query": task_query})
    persisted_attempt = row_attempt if row_attempt is not None else pending_attempt
    call_id = row_call_id or f"call-{rig.id}-{task.task_id}-a{persisted_attempt}"
    now = utc_now_iso()
    async with rig.db.transaction() as session:
        session.add(PlanModel(plan_id="plan-l1proof", run_id=rig.id, version=1, status="executing",
                              plan_json="{}", created_at=now, updated_at=now))
        session.add(TaskModel(task_id=task.task_id, run_id=rig.id, plan_id="plan-l1proof",
                              task_type=task.task_type, source_mode=task.source_mode, status="running",
                              task_json=json_text(task.model_dump(mode="json")), created_at=now, updated_at=now))
        if insert_l1:
            session.add(ToolCallModel(
                tool_call_id=call_id, run_id=rig.id, task_id=task.task_id,
                tool_name=row_tool, source_mode=row_source, status=row_status,
                args_json=json_text(row_args if row_args is not None else {"query": task_query}),
                result_json=json_text({"retrieval_results": []}) if row_status == "completed" else None,
                created_at=now, completed_at=now if row_status in {"completed", "failed"} else None,
            ))
    pending = PendingAction(
        task=task.model_dump(mode="json"),
        rubric=build_task_rubric(task.task_id, description=task.description, source_mode="web", min_evidence=0).model_dump(mode="json"),
        attempt=pending_attempt, plan_generation=pending_generation,
        verifier_policy=({
            "mode": "deterministic", "verifier_version": "coreact_verifier_v1",
            "semantic_allowed": False, "semantic_required": False, "rubric_semantic_check": False,
        } if verifier_policy == "default" else verifier_policy),
    )
    driver = SimpleNamespace(coreact_loop=CoreActLoopState(pending_batch=[pending]), state=None)
    await RuntimePersistMixin._recover_partial_attempts(runtime, context, driver)
    return driver, pending, call_id


@pytest.mark.asyncio
async def test_l1_preflight_reconstructs_same_generation_terminal_call_read_only(rig):
    driver, pending, call_id = await _prepare_l1_preflight(
        rig, pending_attempt=2, task_query="corrected query", row_args={"query": "corrected query"},
    )
    record = driver._recovered_attempts[pending.attempt_key]
    assert record.tool_calls[0].tool_call_id == call_id
    assert record.tool_calls[0].args == {"query": "corrected query"}
    async with rig.db.sessions() as session:
        assert len(list((await session.scalars(select(ToolCallModel).where(ToolCallModel.run_id == rig.id))).all())) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["attempt", "generation", "args", "tool", "source"])
async def test_l1_preflight_rejects_mismatched_identity_or_request(rig, tamper):
    from deepresearch_agent.harness.errors import AppError

    kwargs = {}
    if tamper == "attempt":
        kwargs["pending_attempt"] = 2
        kwargs["row_attempt"] = 2
        kwargs["row_call_id"] = f"call-{rig.id}-other-task-a2"
    elif tamper == "generation":
        kwargs["pending_generation"] = 2
    elif tamper == "args":
        kwargs["row_args"] = []
    elif tamper == "tool":
        kwargs["row_tool"] = "scholar_search"
    elif tamper == "source":
        kwargs["row_source"] = "scholar"
    with pytest.raises(AppError):
        await _prepare_l1_preflight(rig, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [
    None,
    {"mode": "semantic_optional", "verifier_version": "coreact_verifier_v1"},
    {"mode": "semantic_required", "verifier_version": "coreact_verifier_v1"},
    {"mode": "deterministic", "verifier_version": "unknown"},
    {"mode": "deterministic", "verifier_version": "coreact_verifier_v1", "semantic_allowed": True},
])
async def test_l1_preflight_rejects_missing_or_non_deterministic_verifier_policy(rig, policy):
    from deepresearch_agent.harness.errors import AppError

    with pytest.raises(AppError):
        await _prepare_l1_preflight(rig, verifier_policy=policy)


@pytest.mark.asyncio
async def test_missing_l1_is_inconclusive_and_does_not_create_recovered_attempt(rig):
    driver, pending, _ = await _prepare_l1_preflight(rig, insert_l1=False)
    assert driver._recovered_attempts == {}
    assert pending.attempt_key not in driver._recovered_attempts


async def _seed_observed_unknown_batch(
    rig, tmp_path, *, count=1, missing_l1=(), divergent_freeze=False,
    duplicate_marker=False, tamper_artifact=None, contradictory_evidence=False,
    unsupported_policy=False, unregistered_ledger_prefix=False, shared_url=False,
    retry_positions=(), unexecuted_positions=(), dispatch_proof=False, separate_batches=False, failed_l1=False,
):
    from deepresearch_agent.harness.action_models import canonical_sha256
    from deepresearch_agent.harness.contracts import SourceMode
    from deepresearch_agent.retrieval.base import ToolCallContext
    from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    context.plan_version = 1
    context.status = RunStatus.EXECUTING
    now = utc_now_iso()
    batch_id = "a1086ab2-a08a-49cb-95d5-0c9b3b33db85"
    provider = TavilyProvider(
        api_key="offline-placeholder", client=object(), artifact_store=runtime.artifact_store,
        cache_dir=tmp_path / "unknown-preflight-cache",
    )
    tasks = []
    pending_items = []
    markers = []
    database_rows = []
    artifact_paths = []
    attempts = [(index, 1) for index in range(count)] + [(index, 2) for index in retry_positions]
    for index, attempt in attempts:
        query = f"offline query {index}" if attempt == 1 else f"offline correction {index}"
        task_id = f"tg1_unknown_pf_{index}"
        task = TaskNode(
            task_id=task_id, task_type="web_search", source_mode="web",
            description=query, parameters={"query": query}, status="running",
        )
        call_id = f"call-{rig.id}-{task_id}-a{attempt}"
        frozen_policy = {
            "mode": "deterministic", "verifier_version": "coreact_verifier_v1",
            "semantic_allowed": False, "semantic_required": False,
            "rubric_semantic_check": False,
        }
        pending = PendingAction(
            task=task.model_dump(mode="json"),
            rubric=build_task_rubric(
                task_id, description=query, source_mode="web", min_evidence=1,
            ).model_dump(mode="json"),
            attempt=attempt, plan_generation=1, batch_id=batch_id, batch_pos=index,
            batch_executed_queries=["web_search:prior query"],
            batch_prior_ledger_ids=[], verifier_policy=frozen_policy,
        )
        pending_items.append(pending)
        markers.append({
            "run_id": rig.id, "plan_generation": 1, "task_id": task_id,
            "action_id": pending.action_id, "attempt": attempt,
            "query_fingerprint": canonical_sha256(task.parameters),
            "reason": "DISPATCH_OUTCOME_UNKNOWN",
        })
        if attempt == 1:
            tasks.append(task)
        if index in unexecuted_positions:
            continue

        raw = {"results": [{
            "url": "https://example.com/preflight/shared" if shared_url else f"https://example.com/preflight/{index}/{attempt}",
            "title": f"Result {index}",
            "raw_content": "shared evidence body" if shared_url else f"evidence for {query}",
        }]}
        reference = provider._store_raw(
            ToolCallContext(
                run_id=rig.id, task_id=task_id, tool_call_id=call_id,
                source_mode=SourceMode.WEB,
            ),
            raw,
        )
        results = provider._map_results(raw, artifact=reference, query=query)
        result = {"provider": "tavily_search", "source_mode": "web",
                  "retrieval_results": [item.to_dict() for item in results]}
        raw_artifact = runtime.artifact_store.read_strict(reference["artifact_path"], reference["artifact_sha256"])
        artifact_paths.append(reference["artifact_path"])
        artifact_row = ArtifactModel(
            artifact_id=reference["artifact_id"], run_id=rig.id,
            relative_path=reference["artifact_path"], mime_type="application/json",
            size_bytes=len(raw_artifact), sha256=reference["artifact_sha256"], created_at=now,
        )
        cloned_results = [type(item).from_dict(item.to_dict()) for item in results]
        assigned = runtime.evidence_ledger.assign(
            run_id=rig.id, task_id=task_id, tool_call_id=call_id,
            provider="web_search", results=cloned_results,
        )
        evidence_rows = [EvidenceModel(
            evidence_id=data.evidence_id, run_id=rig.id, task_id=task_id,
            tool_call_id=call_id, source_mode=data.source_mode.value,
            provider=data.provider, source_id=data.source_id, title=data.title,
            summary=data.summary,
            metadata_json=json_text(item.metadata.model_dump(mode="json")),
            content_hash=data.content_hash, artifact_id=data.artifact_id,
            score=data.score, created_at=now,
        ) for item, data in assigned]
        if not failed_l1:
            database_rows.extend([artifact_row, *evidence_rows])
        if index not in missing_l1:
            database_rows.append(ToolCallModel(
                tool_call_id=call_id, run_id=rig.id, task_id=task_id,
                tool_name="web_search", source_mode="web", status="failed" if failed_l1 else "completed",
                args_json=json_text({"query": query}), result_json=None if failed_l1 else json_text(result),
                error_code="TOOL_FAILED" if failed_l1 else None,
                created_at=now, completed_at=now,
            ))

    async with rig.db.transaction() as session:
        await session.execute(update(RunModel).where(RunModel.run_id == rig.id).values(
            status="executing", current_stage="executing",
        ))
        session.add(PlanModel(
            plan_id="plan-unknown-preflight", run_id=rig.id, version=1,
            status="executing", plan_json=json_text({"plan_id": "plan-unknown-preflight"}),
            created_at=now, updated_at=now,
        ))
        for task in tasks:
            session.add(TaskModel(
                task_id=task.task_id, run_id=rig.id, plan_id="plan-unknown-preflight",
                task_type=task.task_type, source_mode=task.source_mode, status="running",
                task_json=json_text(task.model_dump(mode="json")), created_at=now, updated_at=now,
            ))
        evidence_ids = set()
        for row in database_rows:
            if isinstance(row, EvidenceModel):
                if row.evidence_id in evidence_ids:
                    continue
                evidence_ids.add(row.evidence_id)
            session.add(row)

    if divergent_freeze and len(pending_items) > 1:
        pending_items[-1].batch_executed_queries = ["web_search:changed boundary"]
    if unsupported_policy:
        pending_items[0].verifier_policy["semantic_allowed"] = True
    if unregistered_ledger_prefix:
        for item in pending_items:
            item.batch_prior_ledger_ids = ["ev_unregistered_prefix"]
    if contradictory_evidence:
        async with rig.db.transaction() as session:
            await session.execute(update(EvidenceModel).where(
                EvidenceModel.run_id == rig.id,
                EvidenceModel.task_id == tasks[0].task_id,
            ).values(summary="contradictory registered evidence"))
    if tamper_artifact is not None:
        (runtime.artifact_store.root / artifact_paths[tamper_artifact]).write_bytes(b"tampered")

    if duplicate_marker:
        markers.append(dict(markers[0]))
    committed_attempts = []
    if retry_positions:
        markers = markers[-1:]
        committed_attempts = [item.attempt_key for item in pending_items[:-1]]
    if separate_batches:
        first, second = pending_items
        second.batch_id = "6d5b17da-29a0-41a6-98f2-8cc2c921054f"
        second.batch_pos = 0
        second.batch_prior_ledger_ids = [next(row.evidence_id for row in database_rows if isinstance(row, EvidenceModel))]
        committed_attempts = [first.attempt_key]
        markers = markers[1:]
    context.workflow_state = {"coreact": {
        "observed_unknowns": markers,
        "pending_batch": [item.model_dump(mode="json") for item in (pending_items[1:] if separate_batches else pending_items)],
        "committed_action_attempts": committed_attempts,
    }}

    initial_members = [item for item in pending_items if item.attempt == 1]
    intent_members = [initial_members[:1] if separate_batches else initial_members]
    if separate_batches:
        intent_members.append(initial_members[1:])
    intent_members.extend([item] for item in pending_items if item.attempt == 2)
    first_evidence_by_id = {}
    for row in database_rows:
        if isinstance(row, EvidenceModel):
            first_evidence_by_id.setdefault(row.evidence_id, row)
    evidence_by_owner = {}
    for row in first_evidence_by_id.values():
        evidence_by_owner.setdefault(row.tool_call_id, []).append(row)
    ordered_events = []
    added_evidence = set()
    committed_set = set(committed_attempts)
    for index, attempt in attempts:
        if index in unexecuted_positions or f"action_tg1_unknown_pf_{index}#a{attempt}" not in committed_set:
            continue
        task_id = f"tg1_unknown_pf_{index}"
        call_id = f"call-{rig.id}-{task_id}-a{attempt}"
        ordered_events.append(RunEventModel(
            run_id=rig.id, event_type="tool.completed", stage="executing",
            payload_json=json_text({"task_id": task_id, "tool_call_id": call_id,
                                    "tool_name": "web_search", "status": "success"}),
            schema_version=1, created_at=now,
        ))
        for row in evidence_by_owner.get(call_id, []):
            if row.evidence_id in added_evidence:
                continue
            added_evidence.add(row.evidence_id)
            ordered_events.append(RunEventModel(
                run_id=rig.id, event_type="evidence.added", stage="executing",
                payload_json=json_text({"task_id": row.task_id, "evidence_id": row.evidence_id,
                                        "source_mode": row.source_mode}),
                schema_version=1, created_at=now,
            ))

    async with rig.db.transaction() as session:
        versions = list(await session.scalars(
            select(CheckpointModel.version).where(CheckpointModel.run_id == rig.id),
        ))
        version = max(versions, default=0) + 1
        def add_checkpoint(workflow):
            nonlocal version
            state = context.model_dump(mode="json")
            state["workflow_state"] = workflow
            serialized = json_text(state)
            checkpoint = CheckpointModel(
                checkpoint_id=f"chk-{rig.id}-{version}", run_id=rig.id, version=version,
                stage="executing", state_json=serialized,
                state_hash=hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
                schema_version=1, created_at=now,
            )
            session.add(checkpoint)
            version += 1
            return checkpoint

        calls = {row.tool_call_id: row for row in database_rows if isinstance(row, ToolCallModel)}
        cursor = []
        for members in intent_members:
            serialized_members = [item.model_dump(mode="json") for item in members]
            checkpoint = add_checkpoint({"coreact": {
                "phase": "act", "pending_batch": serialized_members, "pending_action": serialized_members[0],
                "committed_action_attempts": list(cursor),
            }})
            if dispatch_proof:
                await _seed_dispatch_events(session, checkpoint, members, calls)
            cursor.extend(item.attempt_key for item in members if item.attempt_key in committed_set)
            if separate_batches and members[0] is initial_members[0]:
                session.add_all(ordered_events)
                await session.flush()
        if committed_attempts:
            add_checkpoint({"coreact": {
                "committed_action_attempts": committed_attempts,
                "pending_batch": context.workflow_state["coreact"]["pending_batch"],
            }})
        add_checkpoint(context.workflow_state)
        if not separate_batches:
            session.add_all(ordered_events)
    context.checkpoint_version = version - 1
    return runtime, context


async def _seed_proven_observed_unknown_batch(rig, tmp_path, *, dispatch_proof=True, **options):
    return await _seed_observed_unknown_batch(rig, tmp_path, dispatch_proof=dispatch_proof, **options)


async def _seed_dispatch_events(session, checkpoint, members, calls):
    from backend.app.schemas import RunEventCreate
    from deepresearch_agent.persistence.repositories import EventRepository

    payload = {
        "run_id": checkpoint.run_id, "plan_generation": members[0].plan_generation,
        "batch_id": members[0].batch_id, "checkpoint_id": checkpoint.checkpoint_id,
        "checkpoint_version": checkpoint.version, "checkpoint_hash": checkpoint.state_hash,
        "members": [{
            "task_id": item.task["task_id"], "attempt_key": item.attempt_key,
            "attempt": item.attempt, "position": item.batch_pos,
            "tool_call_id": f"call-{checkpoint.run_id}-{item.task['task_id']}-a{item.attempt}",
            "request_hash": canonical_sha256(item.task["parameters"]),
            "frozen_hash": canonical_sha256(item.model_dump(mode="json")),
        } for item in members],
    }
    intent = await EventRepository.append_in_transaction(session, RunEventCreate(
        run_id=checkpoint.run_id, stage="executing", event_type="coreact.dispatch_intent", payload=payload,
    ))
    for member in payload["members"]:
        row = calls.get(member["tool_call_id"])
        if row is not None:
            await EventRepository.append_in_transaction(session, RunEventCreate(
                run_id=checkpoint.run_id, stage="executing", event_type="coreact.tool_terminal",
                payload={"tool_call_id": row.tool_call_id, "intent_event_id": intent.event_id,
                         "l1_hash": _terminal_row_hash(row)},
            ))


async def _rewrite_latest_checkpoint_workflow(rig, context):
    async with rig.db.transaction() as session:
        checkpoint = await session.scalar(select(CheckpointModel).where(
            CheckpointModel.run_id == rig.id,
        ).order_by(CheckpointModel.version.desc()).limit(1))
        state = json.loads(checkpoint.state_json)
        state["workflow_state"] = deepcopy(context.workflow_state)
        checkpoint.state_json = json_text(state)
        checkpoint.state_hash = hashlib.sha256(checkpoint.state_json.encode("utf-8")).hexdigest()


async def _append_observed_batch_history(rig, context, committed_keys):
    loop = deepcopy(context.workflow_state["coreact"])
    loop["observed_unknowns"] = []
    loop["phase"] = "act"
    loop["pending_action"] = loop["pending_batch"][0]
    now = utc_now_iso()
    events = []
    async with rig.db.sessions() as session:
        for key in committed_keys:
            action_id, attempt = key.rsplit("#a", 1)
            task_id = action_id.removeprefix("action_")
            call_id = f"call-{rig.id}-{task_id}-a{attempt}"
            call = await session.get(ToolCallModel, call_id)
            if call is None:
                continue
            events.append(RunEventModel(
                run_id=rig.id, event_type="tool.failed" if call.status == "failed" else "tool.completed",
                stage="executing", payload_json=json_text({
                    "task_id": task_id, "tool_call_id": call_id, "tool_name": call.tool_name,
                    "status": call.status,
                }), schema_version=1, created_at=now,
            ))
            for evidence in await session.scalars(select(EvidenceModel).where(
                EvidenceModel.run_id == rig.id, EvidenceModel.tool_call_id == call_id,
            )):
                events.append(RunEventModel(
                    run_id=rig.id, event_type="evidence.added", stage="executing",
                    payload_json=json_text({
                        "task_id": evidence.task_id, "evidence_id": evidence.evidence_id,
                        "source_mode": evidence.source_mode,
                    }), schema_version=1, created_at=now,
                ))

    workflows = [{"coreact": loop}, context.workflow_state]
    async with rig.db.transaction() as session:
        versions = list(await session.scalars(
            select(CheckpointModel.version).where(CheckpointModel.run_id == rig.id),
        ))
        version = max(versions, default=0) + 1
        for workflow in workflows:
            state = context.model_dump(mode="json")
            state["workflow_state"] = workflow
            serialized = json_text(state)
            session.add(CheckpointModel(
                checkpoint_id=f"chk-{rig.id}-{version}", run_id=rig.id, version=version,
                stage="executing", state_json=serialized,
                state_hash=hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
                schema_version=1, created_at=now,
            ))
            version += 1
        for row in events:
            session.add(row)
    context.checkpoint_version = version - 1


async def _observed_preflight_db_snapshot(rig):
    snapshot = {}
    for model in (RunModel, PlanModel, TaskModel, ToolCallModel, ArtifactModel, EvidenceModel,
                  CheckpointModel, RunEventModel):
        async with rig.db.sessions() as session:
            rows = list((await session.scalars(select(model).where(model.run_id == rig.id))).all())
            snapshot[model.__name__] = sorted(
                tuple(repr(getattr(row, column.name)) for column in model.__table__.columns)
                for row in rows
            )
    return snapshot


@pytest.fixture
def observed_read_only(rig, monkeypatch):
    from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

    monkeypatch.setattr(TavilyProvider, "search", lambda *_args, **_kwargs: pytest.fail("provider dispatched"))

    async def run(runtime, context):
        before_context = context.model_dump(mode="json")
        driver = rig.last.driver
        before_driver = driver.snapshot() if driver is not None else None
        before_db = await _observed_preflight_db_snapshot(rig)
        before_dispatch = rig.counts.copy()
        engine = rig.db.engine.sync_engine

        def require_select(conn, cursor, statement, parameters, execution_context, executemany):
            assert statement.lstrip().upper().startswith("SELECT"), statement

        event.listen(engine, "before_cursor_execute", require_select)
        try:
            return await runtime._preflight_observed_unknown_batch(context)
        finally:
            event.remove(engine, "before_cursor_execute", require_select)
            assert context.model_dump(mode="json") == before_context
            assert rig.last.driver is driver
            if driver is not None:
                assert driver.snapshot() == before_driver
            assert rig.counts == before_dispatch
            assert await _observed_preflight_db_snapshot(rig) == before_db

    return run


@pytest.mark.asyncio
async def test_observed_unknown_batch_preflight_is_ordered_verified_and_read_only(rig, tmp_path, monkeypatch):
    from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2)
    markers = context.workflow_state["coreact"]["observed_unknowns"]
    context.workflow_state["coreact"]["observed_unknowns"] = list(reversed(markers))
    before_context = context.model_dump(mode="json")
    before_db = await _observed_preflight_db_snapshot(rig)
    monkeypatch.setattr(TavilyProvider, "search", lambda *_args, **_kwargs: pytest.fail("provider dispatched"))

    preview = await runtime._preflight_observed_unknown_batch(context)

    assert preview["run_id"] == rig.id
    assert [item["batch_pos"] for item in preview["items"]] == [0, 1]
    assert [item["task_id"] for item in preview["items"]] == ["tg1_unknown_pf_0", "tg1_unknown_pf_1"]
    assert all(item["verdict"]["passed"] is True for item in preview["items"])
    assert all(item["batch_executed_queries"] == ["web_search:prior query"] for item in preview["items"])
    assert all(item["batch_prior_ledger_ids"] == [] for item in preview["items"])
    assert context.model_dump(mode="json") == before_context
    assert await _observed_preflight_db_snapshot(rig) == before_db


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "missing-sibling-l1", "divergent-freeze", "duplicate-marker", "tampered-artifact",
    "contradictory-evidence", "unsupported-policy", "unregistered-ledger-prefix",
])
async def test_observed_unknown_batch_preflight_rejects_entire_batch_without_side_effects(rig, tmp_path, case):
    missing = {1} if case == "missing-sibling-l1" else ()
    runtime, context = await _seed_proven_observed_unknown_batch(
        rig, tmp_path, count=2,
        missing_l1=missing,
        divergent_freeze=case == "divergent-freeze",
        duplicate_marker=case == "duplicate-marker",
        tamper_artifact=1 if case == "tampered-artifact" else None,
        contradictory_evidence=case == "contradictory-evidence",
        unsupported_policy=case == "unsupported-policy",
        unregistered_ledger_prefix=case == "unregistered-ledger-prefix",
    )
    before_context = context.model_dump(mode="json")
    before_db = await _observed_preflight_db_snapshot(rig)

    with pytest.raises(AppError):
        await runtime._preflight_observed_unknown_batch(context)

    assert context.model_dump(mode="json") == before_context
    assert await _observed_preflight_db_snapshot(rig) == before_db


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["trusted", "missing-l1", "damaged-artifact", "conflicting-batch"])
async def test_observed_unknown_preflight_requires_verified_non_marker_history_prefix(
    rig, tmp_path, observed_read_only, case,
):
    runtime, context = await _seed_proven_observed_unknown_batch(
        rig, tmp_path, count=2, missing_l1={0} if case == "missing-l1" else (),
        tamper_artifact=0 if case == "damaged-artifact" else None,
    )
    loop = context.workflow_state["coreact"]
    loop["observed_unknowns"] = loop["observed_unknowns"][1:]
    loop["committed_action_attempts"] = ["action_tg1_unknown_pf_0#a1"]
    if case == "conflicting-batch":
        loop["pending_batch"][1]["batch_id"] = "0d4d4249-0f28-4451-bb7f-730bc3bca271"
        loop["pending_batch"][1]["batch_pos"] = 0
    await _append_observed_batch_history(
        rig, context, ["action_tg1_unknown_pf_0#a1"],
    )
    if case != "trusted":
        with pytest.raises(AppError):
            await observed_read_only(runtime, context)
        return

    preview = await observed_read_only(runtime, context)
    assert [item["batch_pos"] for item in preview["items"]] == [1]
    assert len(preview["items"][0]["verdict_ledger_ids"]) == 2


@pytest.mark.asyncio
async def test_observed_unknown_preflight_leaves_later_unexecuted_pending_unsettled(rig, tmp_path, observed_read_only):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2, unexecuted_positions={1})
    loop = context.workflow_state["coreact"]
    loop["observed_unknowns"] = loop["observed_unknowns"][:1]
    await _rewrite_latest_checkpoint_workflow(rig, context)
    preview = await observed_read_only(runtime, context)
    assert [item["batch_pos"] for item in preview["items"]] == [0]
    assert len(preview["items"][0]["verdict_ledger_ids"]) == 1
    assert len(loop["pending_batch"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", [None, 0, 1])
async def test_observed_unknown_preflight_allows_shared_evidence_with_trusted_owner(
    rig, tmp_path, observed_read_only, damage,
):
    runtime, context = await _seed_proven_observed_unknown_batch(
        rig, tmp_path, count=2, shared_url=True, tamper_artifact=damage,
    )
    async with rig.db.sessions() as session:
        evidence = list(await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id)))
        artifacts = list(await session.scalars(select(ArtifactModel).where(ArtifactModel.run_id == rig.id)))
    assert len(evidence) == 1 and len(artifacts) == 2
    if damage is not None:
        with pytest.raises(AppError) as error:
            await observed_read_only(runtime, context)
        assert error.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
        return

    preview = await observed_read_only(runtime, context)
    assert [item["verdict"]["passed"] for item in preview["items"]] == [True, True]
    owner, consumer = [item["evidence"][0] for item in preview["items"]]
    assert owner["result_id"] == consumer["result_id"] == evidence[0].evidence_id
    assert owner["metadata"]["extra"]["artifact_id"] == evidence[0].artifact_id
    assert owner["metadata"]["extra"]["artifact_id"] != consumer["metadata"]["extra"]["artifact_id"]


@pytest.mark.asyncio
async def test_observed_unknown_preflight_can_derive_prospective_l2_without_writing(rig, tmp_path, observed_read_only):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2)
    async with rig.db.transaction() as session:
        await session.execute(delete(EvidenceModel).where(
            EvidenceModel.run_id == rig.id, EvidenceModel.task_id == "tg1_unknown_pf_1",
        ))
    preview = await observed_read_only(runtime, context)
    assert len(preview["items"]) == 2 and preview["items"][1]["evidence"]


@pytest.mark.asyncio
async def test_observed_unknown_preflight_rejects_later_sibling_in_frozen_ledger(
    rig, tmp_path, monkeypatch, observed_read_only,
):
    from deepresearch_agent.harness.coreact_verifier import CoreActVerifier

    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2)
    async with rig.db.sessions() as session:
        later = await session.scalar(select(EvidenceModel).where(
            EvidenceModel.run_id == rig.id, EvidenceModel.task_id == "tg1_unknown_pf_1",
        ))
    for item in context.workflow_state["coreact"]["pending_batch"]:
        item["batch_prior_ledger_ids"] = [later.evidence_id]
    seen: list[tuple[str, set[str]]] = []
    original_verify = CoreActVerifier.verify

    def capture(self, **kwargs):
        seen.append((kwargs["task"].task_id, set(kwargs["ledger_ids"])))
        return original_verify(self, **kwargs)

    monkeypatch.setattr(CoreActVerifier, "verify", capture)
    with pytest.raises(AppError):
        await observed_read_only(runtime, context)

    assert seen == []


@pytest.mark.asyncio
async def test_observed_unknown_preflight_verdict_ledger_prefix_follows_batch_order(rig, tmp_path, monkeypatch, observed_read_only):
    from deepresearch_agent.harness.coreact_verifier import CoreActVerifier

    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2)
    seen: list[tuple[str, set[str], set[str]]] = []
    original_verify = CoreActVerifier.verify

    def capture(self, **kwargs):
        seen.append((kwargs["task"].task_id, set(kwargs["ledger_ids"]), set(kwargs["executed_queries"])))
        return original_verify(self, **kwargs)

    monkeypatch.setattr(CoreActVerifier, "verify", capture)
    preview = await observed_read_only(runtime, context)
    first_id, second_id = [item["evidence"][0]["result_id"] for item in preview["items"]]
    assert seen == [
        ("tg1_unknown_pf_0", {first_id}, {"web_search:prior query"}),
        ("tg1_unknown_pf_1", {first_id, second_id}, {"web_search:prior query"}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "completed-error-code", "completed-no-time", "failed-success-payload", "unknown-provider", "non-sha256",
])
async def test_observed_unknown_preflight_rejects_inconsistent_terminal_l1_without_side_effects(
    rig, tmp_path, observed_read_only, case,
):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path)
    async with rig.db.transaction() as session:
        values = {}
        if case == "completed-error-code":
            values["error_code"] = "PROVIDER_ERROR"
        elif case == "completed-no-time":
            values["completed_at"] = None
        elif case == "failed-success-payload":
            values.update(status="failed", error_code="TOOL_FAILED")
        elif case == "unknown-provider":
            result = {"provider": "unrecognized_provider", "source_mode": "web", "retrieval_results": []}
            values["result_json"] = json_text(result)
        elif case == "non-sha256":
            row = await session.get(ToolCallModel, f"call-{rig.id}-tg1_unknown_pf_0-a1")
            result = json.loads(row.result_json)
            result["retrieval_results"][0]["metadata"]["content_hash"] = "not-a-sha256"
            values["result_json"] = json_text(result)
        if values:
            await session.execute(update(ToolCallModel).where(
                ToolCallModel.run_id == rig.id,
            ).values(**values))
    with pytest.raises(AppError) as error:
        await observed_read_only(runtime, context)
    if case in {"failed-success-payload", "unknown-provider", "non-sha256"}:
        assert error.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED


@pytest.mark.asyncio
async def test_observed_unknown_preflight_accepts_controlled_terminal_failure(rig, tmp_path, observed_read_only):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, failed_l1=True)
    preview = await observed_read_only(runtime, context)
    assert preview["items"][0]["verdict"]["passed"] is False
    assert preview["items"][0]["evidence"] == preview["items"][0]["verdict_ledger_ids"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "trusted", "missing-initial-l1", "missing-initial-intent-and-cursor", "omitted-retry",
    "wrong-history-order", "wrong-event-order",
])
async def test_observed_unknown_retry_requires_all_initials_and_executed_retries(
    rig, tmp_path, monkeypatch, observed_read_only, case,
):
    from deepresearch_agent.harness.coreact_verifier import CoreActVerifier

    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=3, retry_positions=(0, 1))
    loop = context.workflow_state["coreact"]
    loop["pending_batch"].reverse()
    if case == "missing-initial-l1":
        async with rig.db.transaction() as session:
            await session.execute(delete(ToolCallModel).where(
                ToolCallModel.tool_call_id == f"call-{rig.id}-tg1_unknown_pf_2-a1",
            ))
    elif case == "missing-initial-intent-and-cursor":
        loop["pending_batch"] = [item for item in loop["pending_batch"]
                                 if (item["batch_pos"], item["attempt"]) != (2, 1)]
        loop["committed_action_attempts"].remove("action_tg1_unknown_pf_2#a1")
    elif case == "omitted-retry":
        loop["pending_batch"] = [item for item in loop["pending_batch"]
                                 if (item["batch_pos"], item["attempt"]) != (0, 2)]
        loop["committed_action_attempts"].pop()
    elif case == "wrong-history-order":
        loop["committed_action_attempts"][1:] = reversed(loop["committed_action_attempts"][1:])
    elif case == "wrong-event-order":
        async with rig.db.sessions() as session:
            events = list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == rig.id, RunEventModel.event_type == "tool.completed",
            ).order_by(RunEventModel.event_id)))
        first, second = events[:2]
        first_payload, second_payload = json.loads(first.payload_json), json.loads(second.payload_json)
        async with rig.db.transaction() as session:
            await session.execute(update(RunEventModel).where(
                RunEventModel.event_id == first.event_id,
            ).values(payload_json=json_text(second_payload)))
            await session.execute(update(RunEventModel).where(
                RunEventModel.event_id == second.event_id,
            ).values(payload_json=json_text(first_payload)))

    captured = []
    verify = CoreActVerifier.verify

    def capture(self, **kwargs):
        captured.append((set(kwargs["ledger_ids"]), set(kwargs["executed_queries"])))
        return verify(self, **kwargs)

    monkeypatch.setattr(CoreActVerifier, "verify", capture)
    if case != "trusted":
        with pytest.raises(AppError):
            await observed_read_only(runtime, context)
        assert captured == []
        return

    async with rig.db.sessions() as session:
        ids = set(await session.scalars(select(EvidenceModel.evidence_id).where(EvidenceModel.run_id == rig.id)))
    preview = await observed_read_only(runtime, context)
    assert len(ids) == 5
    assert captured == [(ids, {"web_search:prior query"})]
    assert len(preview["items"]) == 1
    assert preview["items"][0]["attempt_key"] == "action_tg1_unknown_pf_1#a2"
    assert preview["items"][0]["verdict_ledger_ids"] == sorted(ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["trusted", "missing-owner-l1"])
async def test_observed_unknown_preflight_verifies_shared_owner_from_prior_batch(
    rig, tmp_path, observed_read_only, case,
):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2, shared_url=True, separate_batches=True)
    async with rig.db.sessions() as session:
        owner = await session.scalar(select(EvidenceModel).where(EvidenceModel.run_id == rig.id))
    if case == "missing-owner-l1":
        async with rig.db.transaction() as session:
            await session.execute(delete(ToolCallModel).where(ToolCallModel.tool_call_id == owner.tool_call_id))
        with pytest.raises(AppError) as error:
            await observed_read_only(runtime, context)
        assert error.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
        return

    preview = await observed_read_only(runtime, context)
    assert preview["items"][0]["verdict_ledger_ids"] == [owner.evidence_id]
    assert preview["items"][0]["evidence"][0]["metadata"]["extra"]["artifact_id"] != owner.artifact_id


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "trusted", "missing-intent", "missing-terminal", "missing-both", "wrong-batch", "wrong-call",
    "wrong-request", "wrong-generation", "wrong-anchor", "wrong-result", "reversed", "duplicate-intent",
    "duplicate-terminal", "consumer-intent", "missing-first-write", "late-first-write",
])
async def test_prior_shared_owner_needs_its_credentials(rig, tmp_path, observed_read_only, case):
    runtime, context = await _seed_proven_observed_unknown_batch(
        rig, tmp_path, count=2, shared_url=True, separate_batches=True,
    )
    live_context = context.model_copy(update={"workflow_state": {}}, deep=True)
    driver = runtime.workflow_factory(live_context, runtime.events)
    driver.coreact_loop = CoreActLoopState.model_validate(context.workflow_state["coreact"])
    async with rig.db.transaction() as session:
        owner = (await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id))).one()
        rows = list(await session.scalars(select(RunEventModel).where(RunEventModel.run_id == rig.id)
                                         .order_by(RunEventModel.event_id)))
        intents = [row for row in rows if row.event_type == "coreact.dispatch_intent"]
        intent, consumer_intent = intents
        terminal = next(row for row in rows if row.event_type == "coreact.tool_terminal"
                        and json.loads(row.payload_json)["tool_call_id"] == owner.tool_call_id)
        first_write = next(row for row in rows if row.event_type == "evidence.added")
        assert intent.event_id < terminal.event_id < first_write.event_id < consumer_intent.event_id
        intent_payload = json.loads(intent.payload_json)
        terminal_payload = json.loads(terminal.payload_json)
        if case in {"missing-intent", "missing-both"}:
            await session.delete(intent)
        if case in {"missing-terminal", "missing-both"}:
            await session.delete(terminal)
        if case == "wrong-batch":
            intent_payload["batch_id"] = "0d4d4249-0f28-4451-bb7f-730bc3bca271"
        elif case == "wrong-call":
            intent_payload["members"][0]["tool_call_id"] += "-other"
        elif case == "wrong-request":
            intent_payload["members"][0]["request_hash"] = "0" * 64
        elif case == "wrong-generation":
            intent_payload["plan_generation"] += 1
        elif case == "wrong-anchor":
            intent_payload["checkpoint_id"] = json.loads(consumer_intent.payload_json)["checkpoint_id"]
        elif case == "wrong-result":
            terminal_payload["l1_hash"] = "0" * 64
        elif case == "reversed":
            terminal.event_type, intent.event_type = intent.event_type, terminal.event_type
            intent_payload, terminal_payload = terminal_payload, intent_payload
            intent_payload["intent_event_id"] = terminal.event_id
        elif case == "consumer-intent":
            terminal_payload["intent_event_id"] = consumer_intent.event_id
        elif case in {"duplicate-intent", "duplicate-terminal", "late-first-write"}:
            original = {"duplicate-intent": intent, "duplicate-terminal": terminal,
                        "late-first-write": first_write}[case]
            session.add(RunEventModel(
                run_id=rig.id, event_type=original.event_type, stage=original.stage,
                payload_json=original.payload_json, schema_version=original.schema_version,
                created_at=original.created_at,
            ))
        if case in {"missing-first-write", "late-first-write"}:
            await session.delete(first_write)
        intent.payload_json = json_text(intent_payload)
        terminal.payload_json = json_text(terminal_payload)

    if case == "trusted":
        preview = await observed_read_only(runtime, context)
        assert preview["items"][0]["verdict_ledger_ids"] == [owner.evidence_id]
    else:
        with pytest.raises(AppError):
            await observed_read_only(runtime, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_batches", [False, True], ids=["same-batch", "prior-batch"])
@pytest.mark.parametrize("mutation", [
    "trusted", "stage", "tool-name", "missing-tool-name", "task", "call", "run", "event-type", "missing-event",
])
async def test_observed_shared_owner_completion_matches_verified_l1(
    rig, tmp_path, observed_read_only, separate_batches, mutation,
):
    runtime, context = await _seed_proven_observed_unknown_batch(
        rig, tmp_path, count=2, shared_url=True, separate_batches=separate_batches,
    )
    if not separate_batches:
        loop = context.workflow_state["coreact"]
        loop["observed_unknowns"] = loop["observed_unknowns"][1:]
        loop["committed_action_attempts"] = ["action_tg1_unknown_pf_0#a1"]
        await _append_observed_batch_history(rig, context, loop["committed_action_attempts"])

    async with rig.db.transaction() as session:
        owner = (await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id))).one()
        completion = (await session.scalars(select(RunEventModel).where(
            RunEventModel.run_id == rig.id, RunEventModel.event_type == "tool.completed",
        ))).one()
        payload = json.loads(completion.payload_json)
        assert completion.stage == "executing" and payload["tool_call_id"] == owner.tool_call_id
        assert payload["task_id"] == owner.task_id and payload["tool_name"] == "web_search"
        if mutation == "stage":
            completion.stage = "reporting"
        elif mutation == "tool-name":
            payload["tool_name"] = "scholar_search"
        elif mutation == "missing-tool-name":
            del payload["tool_name"]
        elif mutation == "task":
            payload["task_id"] = "tg1_unknown_pf_1"
        elif mutation == "call":
            payload["tool_call_id"] += "-other"
        elif mutation == "run":
            payload["run_id"] = "other-run"
        elif mutation == "event-type":
            completion.event_type = "tool.failed"
        elif mutation == "missing-event":
            await session.delete(completion)
        completion.payload_json = json_text(payload)

    if mutation == "trusted":
        preview = await observed_read_only(runtime, context)
        assert preview["items"][0]["verdict_ledger_ids"] == [owner.evidence_id]
    else:
        with pytest.raises(AppError):
            await observed_read_only(runtime, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["clean", "result", "completion", "error-code"])
async def test_observed_unknown_preflight_only_treats_clean_prepared_rows_as_unexecuted(
    rig, tmp_path, observed_read_only, case,
):
    runtime, context = await _seed_proven_observed_unknown_batch(
        rig, tmp_path, count=2, unexecuted_positions={1},
    )
    context.workflow_state["coreact"]["observed_unknowns"] = [
        marker for marker in context.workflow_state["coreact"]["observed_unknowns"]
        if marker["task_id"] == "tg1_unknown_pf_0"
    ]
    now = utc_now_iso()
    values = {}
    if case == "result":
        values["result_json"] = json_text({"retrieval_results": []})
    elif case == "completion":
        values["completed_at"] = now
    elif case == "error-code":
        values["error_code"] = "TOOL_FAILED"
    async with rig.db.transaction() as session:
        session.add(ToolCallModel(
            tool_call_id=f"call-{rig.id}-tg1_unknown_pf_1-a1", run_id=rig.id,
            task_id="tg1_unknown_pf_1", tool_name="web_search", source_mode="web",
            status="prepared", args_json=json_text({"query": "offline query 1"}),
            created_at=now, **values,
        ))

    await _rewrite_latest_checkpoint_workflow(rig, context)
    if case == "clean":
        preview = await observed_read_only(runtime, context)
        assert [item["task_id"] for item in preview["items"]] == ["tg1_unknown_pf_0"]
        return
    with pytest.raises(AppError):
        await observed_read_only(runtime, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["visible-first-owner", "later-owner"])
async def test_observed_unknown_shared_evidence_requires_first_visible_owner(
    rig, tmp_path, observed_read_only, case,
):
    from deepresearch_agent.agents.multi_agent.core.retrieval_result import RetrievalResult

    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2, shared_url=True)
    async with rig.db.sessions() as session:
        saved = await session.scalar(select(EvidenceModel).where(EvidenceModel.run_id == rig.id))
        later_call = await session.get(ToolCallModel, f"call-{rig.id}-tg1_unknown_pf_1-a1")
    loop = context.workflow_state["coreact"]
    loop["observed_unknowns"] = [marker for marker in loop["observed_unknowns"]
                                 if marker["task_id"] == "tg1_unknown_pf_1"]
    loop["committed_action_attempts"] = ["action_tg1_unknown_pf_0#a1"]
    await _append_observed_batch_history(
        rig, context, ["action_tg1_unknown_pf_0#a1"],
    )

    if case == "later-owner":
        result = json.loads(later_call.result_json)
        evidence = RetrievalResult.from_dict(result["retrieval_results"][0])
        assigned, data = runtime.evidence_ledger.assign(
            run_id=rig.id, task_id=later_call.task_id, tool_call_id=later_call.tool_call_id,
            provider=later_call.tool_name, results=[evidence],
        )[0]
        async with rig.db.transaction() as session:
            await session.execute(update(EvidenceModel).where(
                EvidenceModel.evidence_id == saved.evidence_id,
            ).values(
                task_id=data.task_id, tool_call_id=data.tool_call_id, provider=data.provider,
                source_id=data.source_id, title=data.title, summary=data.summary,
                metadata_json=json_text(assigned.metadata.model_dump(mode="json")),
                content_hash=data.content_hash, artifact_id=data.artifact_id, score=data.score,
            ))
        with pytest.raises(AppError):
            await observed_read_only(runtime, context)
        return

    preview = await observed_read_only(runtime, context)
    assert preview["items"][0]["verdict_ledger_ids"] == [saved.evidence_id]


@pytest.mark.asyncio
async def test_observed_unknown_retry_marker_without_frozen_batch_provenance_is_rejected(rig, tmp_path):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path)
    coreact = context.workflow_state["coreact"]
    pending = coreact["pending_batch"][0]
    pending["attempt"] = 2
    for field in ("batch_id", "batch_pos", "batch_executed_queries", "batch_prior_ledger_ids", "verifier_policy"):
        pending.pop(field)
    coreact["observed_unknowns"][0]["attempt"] = 2
    before_context = context.model_dump(mode="json")
    before_db = await _observed_preflight_db_snapshot(rig)

    with pytest.raises(AppError):
        await runtime._preflight_observed_unknown_batch(context)

    assert context.model_dump(mode="json") == before_context
    assert await _observed_preflight_db_snapshot(rig) == before_db


@pytest.mark.asyncio
async def test_observed_unknown_preflight_rejects_non_executing_run_stage(rig, tmp_path):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path)
    async with rig.db.transaction() as session:
        await session.execute(update(RunModel).where(RunModel.run_id == rig.id).values(
            status="reporting", current_stage="reporting",
        ))
    before_context = context.model_dump(mode="json")
    before_db = await _observed_preflight_db_snapshot(rig)

    with pytest.raises(AppError):
        await runtime._preflight_observed_unknown_batch(context)

    assert context.model_dump(mode="json") == before_context
    assert await _observed_preflight_db_snapshot(rig) == before_db


@pytest.fixture
def artifact_store(tmp_path):
    return ArtifactStore(tmp_path / "artifacts")


def _synced_path(fd):
    return Path(os.readlink(f"/proc/self/fd/{fd}"))


def test_content_addressed_write_has_stable_path_and_digest_identity(artifact_store):
    content = b"settled artifact"
    digest = hashlib.sha256(content).hexdigest()
    first = artifact_store.write_immutable_bytes("runs/r1/report.md", content, sha256=digest)
    second = artifact_store.write_immutable_bytes("runs/r1/./report.md", content, sha256=digest.upper())
    other = artifact_store.write_immutable_bytes("runs/r2/report.md", content, sha256=digest)

    assert first == second
    assert first.relative_path == "runs/r1/report.md"
    assert first.sha256 == digest
    assert first.artifact_id != other.artifact_id
    assert first.artifact_id == "art_39469df42ce1e8e1db63ca80199e1a73"
    assert artifact_store.read_strict(first.relative_path, digest.upper()) == content


def test_0711_ancestor_preserves_legacy_permissions_but_blocks_immutable_publish(tmp_path, monkeypatch):
    ancestor = tmp_path / "traverse-only"
    ancestor.mkdir(mode=0o711)
    root = ancestor / "artifacts"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    store = ArtifactStore(root)
    original_open = os.open

    def deny_ancestor_directory_read(path, flags, *args, **kwargs):
        if Path(path) == ancestor and flags & os.O_DIRECTORY:
            raise PermissionError(errno.EACCES, "search-only ancestor")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_ancestor_directory_read)
    legacy = store.write_text("normal/report.txt", "legacy-compatible")
    assert store.read_verified(legacy.relative_path, "") == b"legacy-compatible"
    assert store.verify(legacy.relative_path, legacy.sha256)

    content = b"immutable"
    with pytest.raises(AppError) as exc:
        store.write_immutable_bytes("run/tavily/call/result.json", content, sha256=hashlib.sha256(content).hexdigest())
    assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    assert exc.value.__cause__.errno == errno.EACCES
    assert not (root / "run").exists()


def test_immutable_write_returns_provider_supplied_proof_version(artifact_store):
    content = b"{}"
    digest = hashlib.sha256(content).hexdigest()
    path = f"run/tavily/call/{digest[:16]}.json"

    stored = artifact_store.write_immutable_bytes(
        path, content, sha256=digest, mime_type="application/json", content_proof_version="tavily_v1",
    )
    assert stored.sha256 == digest
    assert stored.artifact_sha256 == digest
    assert stored.content_proof_version == "tavily_v1"
    assert artifact_store.write_immutable_bytes(path, content, sha256=digest).content_proof_version is None
    assert artifact_store.write_bytes("ordinary", content).content_proof_version is None


def test_artifact_root_retry_after_partial_mkdir_syncs_leftover_ancestor(tmp_path, monkeypatch):
    root = tmp_path / "new-parent" / "new-root"
    original_mkdir = Path.mkdir
    original_fsync = os.fsync
    synced = []

    def fail_root_mkdir(path, *args, **kwargs):
        if path == root:
            original_mkdir(root.parent)
            raise OSError(errno.EIO, "simulated mkdir failure after creating the parent")
        return original_mkdir(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", fail_root_mkdir)
        with pytest.raises(OSError) as exc:
            ArtifactStore(root)
        assert exc.value.errno == errno.EIO
    assert root.parent.is_dir()
    assert not root.exists()

    def record_fsync(fd):
        synced.append(_synced_path(fd))
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_fsync)
    store = ArtifactStore(root)
    content = b"artifact"
    digest = hashlib.sha256(content).hexdigest()
    store.write_immutable_bytes("out", content, sha256=digest)
    assert synced[:len([root, *root.parents])] == [root, *root.parents]


def test_artifact_root_duplicate_construction_keeps_legacy_path_read_only_compatible(tmp_path, monkeypatch):
    root = tmp_path / "new-parent" / "new-root"
    ArtifactStore(root)
    original_open = os.open

    def deny_directory_sync(path, flags, *args, **kwargs):
        if flags & os.O_DIRECTORY:
            raise PermissionError(errno.EACCES, "directory read denied")
        return original_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", deny_directory_sync)
        store = ArtifactStore(root)
        stored = store.write_text("ordinary.txt", "legacy")
        assert store.read_verified(stored.relative_path, "") == b"legacy"

    synced = []
    original_fsync = os.fsync

    def record_fsync(fd):
        synced.append(_synced_path(fd))
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_fsync)
    content = b"immutable"
    digest = hashlib.sha256(content).hexdigest()
    store.write_immutable_bytes("out", content, sha256=digest)
    assert synced[:len([root, *root.parents])] == [root, *root.parents]


def test_artifact_root_fsync_failure_is_retried_before_immutable_publish_succeeds(tmp_path, monkeypatch):
    root = tmp_path / "new-parent" / "new-root"
    store = ArtifactStore(root)
    original_fsync = os.fsync
    failed = []
    content = b"artifact"
    digest = hashlib.sha256(content).hexdigest()

    def fail_parent_once(fd):
        directory = _synced_path(fd)
        if directory == root.parent and not failed:
            failed.append(directory)
            raise OSError(errno.EIO, "simulated parent fsync failure")
        original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_parent_once)
        with pytest.raises(AppError) as exc:
            store.write_immutable_bytes("out", content, sha256=digest)
        assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
        assert exc.value.__cause__.errno == errno.EIO
        assert not (root / "out").exists()

    synced = []

    def record_fsync(fd):
        synced.append(_synced_path(fd))
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_fsync)
    assert store.write_immutable_bytes("out", content, sha256=digest).sha256 == digest
    assert synced[:len([root, *root.parents])] == [root, *root.parents]


def test_content_addressed_write_rejects_same_path_with_different_content(artifact_store):
    first_content = b"first"
    first_digest = hashlib.sha256(first_content).hexdigest()
    artifact_store.write_immutable_bytes("same/path", first_content, sha256=first_digest)
    second_content = b"second"

    with pytest.raises(AppError) as exc:
        artifact_store.write_immutable_bytes("same/path", second_content, sha256=hashlib.sha256(second_content).hexdigest())
    assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    assert artifact_store.read_strict("same/path", first_digest) == first_content
    assert sorted(path.name for path in (artifact_store.root / "same").iterdir()) == ["path"]


@pytest.mark.parametrize("fail_ancestor", [False, True], ids=["reuse", "ancestor-failure"])
def test_immutable_concurrent_loser_syncs_before_winner(artifact_store, monkeypatch, fail_ancestor):
    content = b"concurrent publication"
    digest = hashlib.sha256(content).hexdigest()
    path = "runs/r1/out"
    target = artifact_store.root / path
    original_link = os.link
    original_fsync = os.fsync
    winner_linked = Event()
    release_winner = Event()
    loser_thread = current_thread()
    loser_reuses = False
    loser_post_link_syncs = []

    def pause_winner_after_link(source, destination):
        nonlocal loser_reuses
        if current_thread() is loser_thread:
            try:
                original_link(source, destination)
            except FileExistsError:
                loser_reuses = True
                raise
        else:
            original_link(source, destination)
            winner_linked.set()
            assert release_winner.wait(timeout=10)

    def record_loser_fsync(fd):
        if current_thread() is loser_thread and loser_reuses:
            path = _synced_path(fd)
            loser_post_link_syncs.append(path)
            if fail_ancestor and path == target.parent.parent:
                raise OSError(errno.EIO, "simulated loser ancestor sync failure")
        original_fsync(fd)

    monkeypatch.setattr(os, "link", pause_winner_after_link)
    monkeypatch.setattr(os, "fsync", record_loser_fsync)
    with ThreadPoolExecutor(max_workers=1) as pool:
        winner = pool.submit(artifact_store.write_immutable_bytes, path, content, sha256=digest)
        try:
            assert winner_linked.wait(timeout=5)
            assert target.is_file()
            if fail_ancestor:
                with pytest.raises(AppError) as exc:
                    artifact_store.write_immutable_bytes(path, content, sha256=digest)
                assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
                assert exc.value.__cause__.errno == errno.EIO
                assert loser_post_link_syncs == [target, target.parent, target.parent.parent]
            else:
                loser = artifact_store.write_immutable_bytes(path, content, sha256=digest)
                assert loser_post_link_syncs == [target, target.parent, target.parent.parent, artifact_store.root]
            assert loser_reuses
            assert not winner.done()
        finally:
            release_winner.set()
        first = winner.result(timeout=5)

    if not fail_ancestor:
        assert first == loser
    assert artifact_store.read_strict(path, digest) == content
    assert list(target.parent.iterdir()) == [target]


@pytest.mark.parametrize("reuse", [False, True], ids=["publish", "reuse"])
def test_content_addressed_write_syncs_leaf_to_durable_root(artifact_store, monkeypatch, reuse):
    content = b"ordered durability"
    digest = hashlib.sha256(content).hexdigest()
    target = artifact_store.root / "a/b/out"
    if reuse:
        artifact_store.write_immutable_bytes("a/b/out", content, sha256=digest)
    synced = []
    original_fsync = os.fsync
    original_link = os.link

    def record_fsync(fd):
        synced.append(_synced_path(fd))
        original_fsync(fd)

    def record_link(source, destination):
        synced.append("link")
        original_link(source, destination)

    monkeypatch.setattr(os, "fsync", record_fsync)
    monkeypatch.setattr(os, "link", record_link)
    artifact_store.write_immutable_bytes("a/b/out", content, sha256=digest)

    root_chain = [artifact_store.root, *artifact_store.root.parents]
    assert synced[:len(root_chain)] == root_chain
    offset = len(root_chain)
    assert synced[offset] == artifact_store.root
    assert synced[offset + 1] == target.parent.parent
    assert synced[offset + 2].parent == target.parent
    assert synced[offset + 2].name.startswith(".artifact-")
    assert synced[offset + 3] == "link"
    file_sync = [target] if reuse else []
    assert synced[offset + 4:] == [*file_sync, target.parent, target.parent.parent, artifact_store.root]


@pytest.mark.parametrize("reuse", [False, True], ids=["publish", "reuse"])
def test_content_addressed_write_fails_closed_on_post_link_ancestor_fsync(artifact_store, monkeypatch, reuse):
    content = b"retryable bytes"
    digest = hashlib.sha256(content).hexdigest()
    path = "a/b/out"
    target = artifact_store.root / path
    if reuse:
        artifact_store.write_immutable_bytes(path, content, sha256=digest)
    original_fsync = os.fsync

    original_link = os.link
    link_attempted = False

    def fail_ancestor_sync(fd):
        if link_attempted and _synced_path(fd) == target.parent.parent:
            raise OSError(errno.EIO, "simulated ancestor sync failure")
        original_fsync(fd)

    def record_link(source, destination):
        nonlocal link_attempted
        link_attempted = True
        original_link(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", record_link)
        patch.setattr(os, "fsync", fail_ancestor_sync)
        with pytest.raises(AppError) as exc:
            artifact_store.write_immutable_bytes(path, content, sha256=digest)
        assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
        assert exc.value.__cause__.errno == errno.EIO

    assert artifact_store.write_immutable_bytes(path, content, sha256=digest).sha256 == digest


def test_content_addressed_write_fails_closed_when_hard_links_are_unavailable(artifact_store, monkeypatch):
    def unavailable(*args):
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

    monkeypatch.setattr(os, "link", unavailable)
    content = b"only hard links"
    with pytest.raises(AppError) as exc:
        artifact_store.write_immutable_bytes("out", content, sha256=hashlib.sha256(content).hexdigest())
    assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    assert list(artifact_store.root.iterdir()) == []


@pytest.mark.parametrize("digest", [None, "", "a" * 63, "g" * 64, "a" * 63 + "\n", "0" * 64])
def test_strict_read_and_content_addressed_write_reject_unverified_digest(artifact_store, digest):
    artifact_store.write_bytes("present", b"verified")
    with pytest.raises(AppError) as read_error:
        artifact_store.read_strict("present", digest)
    assert read_error.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    with pytest.raises(AppError) as write_error:
        artifact_store.write_immutable_bytes("new", b"verified", sha256=digest)
    assert write_error.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    assert not (artifact_store.root / "new").exists()


def test_strict_read_rejects_missing_file(artifact_store):
    with pytest.raises(AppError) as exc:
        artifact_store.read_strict("missing", hashlib.sha256(b"expected bytes").hexdigest())
    assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED


@pytest.mark.asyncio
async def test_artifact_registration_preserves_legacy_id_and_rejects_path_rebind(rig, tmp_path):
    from deepresearch_agent.persistence.repositories.trajectory import ArtifactRepository

    content = b"raw tavily response"
    digest = hashlib.sha256(content).hexdigest()
    path = f"{rig.id}/tavily/call-1/{digest[:16]}.json"
    store = ArtifactStore(tmp_path / "artifacts")
    store.write_immutable_bytes(path, content, sha256=digest, content_proof_version="tavily_v1")
    legacy_id = "art_legacy_random_id"
    async with rig.db.transaction() as session:
        session.add(ArtifactModel(
            artifact_id=legacy_id, run_id=rig.id, relative_path=path,
            mime_type="application/json", size_bytes=len(content), sha256=digest,
            created_at=utc_now_iso(),
        ))
    canonical_id = "art_" + hashlib.sha256(f"{path}:{digest}".encode()).hexdigest()[:32]
    proposed = StoredArtifact(canonical_id, path, "application/json", len(content), digest, "tavily_v1")
    async with rig.db.transaction() as session:
        registered = await ArtifactRepository.record_immutable_in_transaction(session, proposed, run_id=rig.id)
    assert registered.artifact_id == legacy_id

    conflict_digest = "0" * 64
    conflicting = StoredArtifact(
        "art_" + hashlib.sha256(f"{path}:{conflict_digest}".encode()).hexdigest()[:32],
        path, proposed.mime_type, proposed.size_bytes, conflict_digest, "tavily_v1",
    )
    with pytest.raises(AppError) as exc:
        async with rig.db.transaction() as session:
            await ArtifactRepository.record_immutable_in_transaction(session, conflicting, run_id=rig.id)
    assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED


@pytest.mark.asyncio
async def test_artifact_and_terminal_l1_share_transaction_rollback(rig, tmp_path):
    from deepresearch_agent.persistence.repositories.trajectory import ArtifactRepository

    content = b"raw tavily response"
    digest = hashlib.sha256(content).hexdigest()
    path = f"{rig.id}/tavily/call-rollback/{digest[:16]}.json"
    artifact = ArtifactStore(tmp_path / "artifacts").write_immutable_bytes(
        path, content, sha256=digest, content_proof_version="tavily_v1",
    )
    with pytest.raises(RuntimeError, match="rollback probe"):
        async with rig.db.transaction() as session:
            await ArtifactRepository.record_immutable_in_transaction(session, artifact, run_id=rig.id)
            session.add(ToolCallModel(
                tool_call_id="call-r29-artifact-rollback", run_id=rig.id, task_id=None,
                tool_name="web_search", source_mode="web", status="completed",
                args_json="{}", result_json=json_text({"artifact_id": artifact.artifact_id}),
                created_at=utc_now_iso(), completed_at=utc_now_iso(),
            ))
            raise RuntimeError("rollback probe")
    async with rig.db.sessions() as session:
        assert await session.get(ArtifactModel, artifact.artifact_id) is None
        assert await session.get(ToolCallModel, "call-r29-artifact-rollback") is None
    assert ArtifactStore(tmp_path / "artifacts").read_strict(path, digest) == content


def test_tavily_raw_artifact_uses_full_json_digest_and_content_addressed_path(tmp_path):
    from deepresearch_agent.harness.contracts import SourceMode
    from deepresearch_agent.retrieval.base import ToolCallContext
    from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

    store = ArtifactStore(tmp_path / "artifacts")
    provider = TavilyProvider(api_key="offline-placeholder", client=object(), artifact_store=store, cache_dir=tmp_path / "cache")
    context = ToolCallContext(run_id="run-r29", task_id="task-r29", tool_call_id="call-r29", source_mode=SourceMode.WEB)
    raw = {"results": [{"url": "https://example.com", "content": "evidence"}], "response_time": 0.1}
    reference = provider._store_raw(context, raw)
    content = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(content).hexdigest()

    assert reference == {
        "artifact_id": "art_" + hashlib.sha256(f"run-r29/tavily/call-r29/{digest[:16]}.json:{digest}".encode()).hexdigest()[:32],
        "artifact_path": f"run-r29/tavily/call-r29/{digest[:16]}.json",
        "artifact_sha256": digest,
        "content_proof_version": "tavily_v1",
        "artifact_size_bytes": str(len(content)),
    }
    assert store.read_strict(reference["artifact_path"], digest) == content


@pytest.mark.asyncio
@pytest.mark.parametrize("registry_conflict,late_failure,pre_registered", [
    (False, False, True), (True, False, True), (False, True, False), (False, True, True),
], ids=["commit", "atomic-conflict", "runtime-late-rollback", "historical-id-late-rollback"])
async def test_tavily_artifact_and_terminal_l1_commit_with_legacy_id_references(
    rig, tmp_path, monkeypatch, registry_conflict, late_failure, pre_registered,
):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from deepresearch_agent.harness.contracts import SourceMode
    from deepresearch_agent.agents.multi_agent.core.execution_record import ExecutionMetadata, ExecutionRecord, ToolCall
    from deepresearch_agent.retrieval.base import SearchFilters, ToolCallContext
    from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    context.status = RunStatus.EXECUTING
    task_id = "tg1_artifact_rt"
    call_id = "call-r29-artifact-a1"
    raw_response = {"results": [{"url": "https://example.com", "content": "raw evidence"}]}

    class OfflineClient:
        def search(self, **kwargs):
            return raw_response

    provider = TavilyProvider(api_key="offline-placeholder", client=OfflineClient(), artifact_store=runtime.artifact_store, cache_dir=tmp_path / "provider-cache")
    results = await provider.search(
        "q", top_k=5, search_depth="advanced", filters=SearchFilters(),
        call_context=ToolCallContext(run_id=rig.id, task_id=task_id, tool_call_id=call_id, source_mode=SourceMode.WEB),
    )
    result = results[0]
    reference = result.metadata.extra
    digest = reference["artifact_sha256"]
    legacy_id = "art_legacy_runtime_random"
    call_result = {
        "provider": "tavily_search", "source_mode": "web", "retrieval_results": [result.to_dict()],
    }
    call = ToolCall(tool_name="web_search", tool_call_id=call_id, source_mode="web", args={"query": "q"}, result=call_result)
    record = ExecutionRecord(
        task_id=task_id, session_id=context.session_id, worker_type="retrieval_executor", inputs={},
        tool_calls=[call], evidence=[result],
        metadata=ExecutionMetadata(worker_type="retrieval_executor", environment={}),
    )

    retrieval_cache = {task_id: [result.to_dict()]}

    class Driver:
        state = SimpleNamespace(execution_context=SimpleNamespace(
            retrieval_cache=retrieval_cache, intermediate_results={}, evidence_registry={},
        ))

        def execution_records(self):
            return [record]

        def evidence_results(self):
            return [(task_id, call_id, "tavily_search", result)]

        def snapshot(self):
            return {
                "coreact": {"committed_action_attempts": [call_id]},
                "state": {"execution_context": {"retrieval_cache": deepcopy(retrieval_cache)}},
            }

        def plan_record(self):
            return None

    expires = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    relative_path = reference["artifact_path"]
    async with rig.db.transaction() as session:
        await session.execute(update(RunModel).where(RunModel.run_id == rig.id).values(
            status="executing", current_stage="executing", lease_owner="r29-artifact-test", lease_expires_at=expires,
        ))
        session.add(PlanModel(plan_id="plan_artifact_runtime", run_id=rig.id, version=1, status="executing", plan_json="{}", created_at=utc_now_iso(), updated_at=utc_now_iso()))
        session.add(TaskModel(task_id=task_id, run_id=rig.id, plan_id="plan_artifact_runtime", task_type="web_search", source_mode="web", status="running", task_json="{}", created_at=utc_now_iso(), updated_at=utc_now_iso()))
        if pre_registered:
            session.add(ArtifactModel(
                artifact_id=legacy_id, run_id=rig.id, relative_path=relative_path, mime_type="application/json",
                size_bytes=int(reference["artifact_size_bytes"]), sha256=("0" * 64 if registry_conflict else digest), created_at=utc_now_iso(),
            ))

    if registry_conflict:
        with pytest.raises(AppError) as exc:
            await runtime._commit_coreact_step(context, Driver(), BudgetManager(BudgetLimits()), owner="r29-artifact-test")
        assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
        async with rig.db.sessions() as session:
            assert await session.get(ToolCallModel, call_id) is None
            assert list(await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id, EvidenceModel.tool_call_id == call_id))) == []
            artifact = (await session.execute(select(ArtifactModel).where(ArtifactModel.relative_path == relative_path))).scalar_one()
        assert artifact.artifact_id == legacy_id and artifact.sha256 == "0" * 64
        return

    if late_failure:
        original_save = CheckpointRepository.save_in_transaction
        driver = Driver()
        budget = BudgetManager(BudgetLimits(), context.budget_usage)
        default_id = reference["artifact_id"]
        expected_id = legacy_id if pre_registered else default_id
        before_context = context.model_dump()
        before_record = record.model_dump()
        before_cache = deepcopy(retrieval_cache)
        before_checkpoint = await runtime.checkpoints.repository.latest(rig.id)

        async def fail_after_checkpoint_flush(*args, **kwargs):
            checkpoint = await original_save(*args, **kwargs)
            checkpoint_state = json.loads(checkpoint.state_json)["workflow_state"]
            staged_cache = checkpoint_state["state"]["execution_context"]["retrieval_cache"]
            assert staged_cache[task_id][0]["metadata"]["extra"]["artifact_id"] == expected_id
            raise RuntimeError("late checkpoint persistence fault")

        with monkeypatch.context() as fault:
            fault.setattr(CheckpointRepository, "save_in_transaction", staticmethod(fail_after_checkpoint_flush))
            with pytest.raises(RuntimeError, match="late checkpoint persistence fault"):
                await runtime._commit_coreact_step(context, driver, budget, owner="r29-artifact-test")
        async with rig.db.sessions() as session:
            artifact = await session.scalar(select(ArtifactModel).where(ArtifactModel.relative_path == relative_path))
            assert (artifact.artifact_id if artifact else None) == (legacy_id if pre_registered else None)
            assert await session.get(ToolCallModel, call_id) is None
            assert list(await session.scalars(select(EvidenceModel).where(EvidenceModel.tool_call_id == call_id))) == []
        checkpoint = await runtime.checkpoints.repository.latest(rig.id)
        assert (checkpoint.checkpoint_id if checkpoint else None) == (
            before_checkpoint.checkpoint_id if before_checkpoint else None
        )
        assert runtime.artifact_store.read_strict(relative_path, digest)
        assert context.model_dump() == before_context
        assert record.model_dump() == before_record
        assert retrieval_cache == before_cache
        assert budget.usage.tool_calls == before_context["budget_usage"]["tool_calls"]
        proof = dict(
            artifact_store=runtime.artifact_store, run_id=rig.id, tool_call_id=call_id,
            relative_path=relative_path, sha256=digest, artifact_id=default_id,
        )
        assert TavilyProvider.has_current_artifact_proof(**proof)

        await runtime._commit_coreact_step(context, driver, budget, owner="r29-artifact-test")
        assert not TavilyProvider.has_current_artifact_proof(**proof)
        async with rig.db.sessions() as session:
            artifacts = list(await session.scalars(select(ArtifactModel).where(ArtifactModel.relative_path == relative_path)))
            l1 = await session.get(ToolCallModel, call_id)
            evidence_rows = list(await session.scalars(select(EvidenceModel).where(EvidenceModel.tool_call_id == call_id)))
        assert [artifact.artifact_id for artifact in artifacts] == [expected_id]
        assert l1.status == "completed"
        assert json.loads(l1.result_json)["retrieval_results"][0]["metadata"]["extra"]["artifact_id"] == expected_id
        assert [evidence.artifact_id for evidence in evidence_rows] == [expected_id]
        assert retrieval_cache[task_id][0]["metadata"]["extra"]["artifact_id"] == expected_id
        assert context.workflow_state["coreact"]["committed_action_attempts"] == [call_id]
        assert budget.usage.tool_calls == before_context["budget_usage"]["tool_calls"] + 1
        return

    await runtime._commit_coreact_step(context, Driver(), BudgetManager(BudgetLimits()), owner="r29-artifact-test")
    async with rig.db.sessions() as session:
        artifact = (await session.execute(select(ArtifactModel).where(ArtifactModel.relative_path == relative_path))).scalar_one()
        l1 = await session.get(ToolCallModel, call_id)
        evidence_rows = list(await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id, EvidenceModel.tool_call_id == call_id)))
    assert artifact.artifact_id == legacy_id
    assert l1.status == "completed"
    assert json.loads(l1.result_json)["retrieval_results"][0]["metadata"]["extra"]["artifact_id"] == legacy_id
    assert len(evidence_rows) == 1 and evidence_rows[0].artifact_id == legacy_id

    changed = provider._store_raw(
        ToolCallContext(run_id=rig.id, task_id=task_id, tool_call_id=call_id, source_mode=SourceMode.WEB),
        {"results": [{"url": "https://example.com", "content": "different response"}]},
    )
    call.result["retrieval_results"][0]["metadata"]["extra"].update(changed)
    result.metadata.extra.update(changed)
    with pytest.raises(AppError) as conflict:
        await runtime._commit_coreact_step(context, Driver(), BudgetManager(BudgetLimits()), owner="r29-artifact-test")
    assert conflict.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    async with rig.db.sessions() as session:
        artifacts = list(await session.scalars(select(ArtifactModel).where(
            ArtifactModel.run_id == rig.id, ArtifactModel.relative_path.like(f"{rig.id}/tavily/%"),
        )))
        l1_after_conflict = await session.get(ToolCallModel, call_id)
    assert len(artifacts) == 1
    assert json.loads(l1_after_conflict.result_json)["retrieval_results"][0]["metadata"]["extra"]["artifact_id"] == legacy_id


@pytest.mark.asyncio
@pytest.mark.parametrize("registered,write_file,accept", [
    (False, True, False), (True, False, False),
])
async def test_l1_recovery_requires_registered_readable_artifact_without_writes(rig, tmp_path, registered, write_file, accept):
    from types import SimpleNamespace
    from deepresearch_agent.harness.runtime_persistence import RuntimePersistMixin

    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    context.plan_version = 1
    task = TaskNode(task_id="tg1_recovery_artifact", task_type="web_search", source_mode="web", description="query", parameters={"query": "query"})
    call_id = f"call-{rig.id}-{task.task_id}-a1"
    raw = b"registered historical raw response"
    digest = hashlib.sha256(raw).hexdigest()
    path = f"{rig.id}/tavily/{call_id}/{digest[:16]}.json"
    canonical_id = "art_" + hashlib.sha256(f"{path}:{digest}".encode()).hexdigest()[:32]
    if write_file:
        runtime.artifact_store.write_immutable_bytes(path, raw, sha256=digest, content_proof_version="tavily_v1")
    result = {
        "provider": "tavily_search", "retrieval_results": [{
            "granularity": "DO", "evidence": "summary", "source": "tavily_search", "source_mode": "web", "score": 0.9,
            "metadata": {"source_id": "https://example.com/", "source_type": "webpage", "content_hash": hashlib.sha256(b"summary").hexdigest(),
                         "extra": {"artifact_id": canonical_id, "artifact_path": path, "artifact_sha256": digest, "content_proof_version": "tavily_v1"}},
        }],
    }
    now = utc_now_iso()
    async with rig.db.transaction() as session:
        session.add(PlanModel(plan_id="plan_recovery_artifact", run_id=rig.id, version=1, status="executing", plan_json="{}", created_at=now, updated_at=now))
        session.add(TaskModel(task_id=task.task_id, run_id=rig.id, plan_id="plan_recovery_artifact", task_type="web_search", source_mode="web", status="running", task_json=json_text(task.model_dump(mode="json")), created_at=now, updated_at=now))
        session.add(ToolCallModel(tool_call_id=call_id, run_id=rig.id, task_id=task.task_id, tool_name="web_search", source_mode="web", status="completed", args_json=json_text({"query": "query"}), result_json=json_text(result), created_at=now, completed_at=now))
        if registered:
            session.add(ArtifactModel(artifact_id=canonical_id, run_id=rig.id, relative_path=path, mime_type="application/json", size_bytes=len(raw), sha256=digest, created_at=now))

    pending = PendingAction(task=task.model_dump(mode="json"), rubric=build_task_rubric(task.task_id, description="query", source_mode="web", min_evidence=0).model_dump(mode="json"), attempt=1, plan_generation=1,
                            verifier_policy={"mode": "deterministic", "verifier_version": "coreact_verifier_v1", "semantic_allowed": False, "semantic_required": False, "rubric_semantic_check": False})
    driver = SimpleNamespace(coreact_loop=CoreActLoopState(pending_batch=[pending]), state=None)
    if accept:
        await RuntimePersistMixin._recover_partial_attempts(runtime, context, driver)
        assert driver._recovered_attempts[pending.attempt_key].tool_calls[0].tool_call_id == call_id
    else:
        with pytest.raises(AppError) as exc:
            await RuntimePersistMixin._recover_partial_attempts(runtime, context, driver)
        assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
        assert not driver._recovered_attempts if hasattr(driver, "_recovered_attempts") else True
    async with rig.db.sessions() as session:
        assert (await session.get(ArtifactModel, canonical_id) is not None) is registered


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_id", [False, True], ids=["canonical", "historical-id"])
@pytest.mark.parametrize(
    "failure_point", ["none", "checkpoint", "broadcast"], ids=["commit", "flush-failure", "post-commit-broadcast-failure"],
)
async def test_real_runtime_batch_tail_replay_keeps_artifact_references(
    rig, tmp_path, monkeypatch, legacy_id, failure_point,
):
    from deepresearch_agent.agents.multi_agent.executor.retrieval_executor import RetrievalExecutor
    from deepresearch_agent.persistence.repositories.trajectory import ArtifactRepository
    from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

    runtime = rig.runtime()
    phases = []

    class OfflineTavilyClient:
        def search(self, **kwargs):
            phases.append("provider")
            return {"results": [{
                "url": "https://example.com/source?utm_source=offline",
                "title": "检索增强研究",
                "raw_content": "检索增强生成是一种结合检索与生成的技术路线。",
                "score": 0.9,
            }]}

    provider = TavilyProvider(
        api_key="offline-placeholder", client=OfflineTavilyClient(),
        artifact_store=runtime.artifact_store, cache_dir=tmp_path / "offline-cache",
    )
    worker = RetrievalExecutor(provider=provider)

    def execute(state, task, *, progress_callback=None):
        outcome = worker.execute_task(task, state, state.plan.to_execution_signal())
        return outcome.success, outcome.error, outcome.record

    monkeypatch.setattr(rig.orchestrator, "execute_action", execute)
    record_artifact = ArtifactRepository.record_immutable_in_transaction

    async def preserve_historical_id(session, artifact, *, run_id):
        existing = await session.scalar(select(ArtifactModel).where(ArtifactModel.relative_path == artifact.relative_path))
        if existing is None:
            phases.append("register")
            if legacy_id:
                session.add(ArtifactModel(
                    artifact_id="art_probe_legacy", run_id=run_id, relative_path=artifact.relative_path,
                    mime_type=artifact.mime_type, size_bytes=artifact.size_bytes, sha256=artifact.sha256,
                    created_at=utc_now_iso(),
                ))
                await session.flush()
        return await record_artifact(session, artifact, run_id=run_id)

    monkeypatch.setattr(ArtifactRepository, "record_immutable_in_transaction", staticmethod(preserve_historical_id))
    commit_calls = []
    commit = runtime._commit_coreact_step
    captured = {}
    seeded_legacy = False
    checkpoint_faulted = False
    if failure_point == "checkpoint":
        original_save = CheckpointRepository.save_in_transaction

        async def fail_after_action_checkpoint(session, run_id, stage, state):
            nonlocal checkpoint_faulted
            checkpoint = await original_save(session, run_id, stage, state)
            coreact = (state.get("workflow_state") or {}).get("coreact") or {}
            if stage == "executing" and coreact.get("committed_action_attempts") and not checkpoint_faulted:
                checkpoint_faulted = True
                raise RuntimeError("injected Runtime action checkpoint failure")
            return checkpoint

        monkeypatch.setattr(CheckpointRepository, "save_in_transaction", staticmethod(fail_after_action_checkpoint))
    if failure_point == "broadcast":
        original_broadcast = runtime.events.broadcast_committed

        async def fail_after_action_commit(event):
            nonlocal checkpoint_faulted
            if event.event_type == "tool.completed" and not checkpoint_faulted:
                checkpoint_faulted = True
                raise RuntimeError("injected post-commit broadcast failure")
            await original_broadcast(event)

        monkeypatch.setattr(runtime.events, "broadcast_committed", fail_after_action_commit)

    async def track_commit(*args, **kwargs):
        nonlocal seeded_legacy
        commit_calls.append("commit")
        context, driver = args[:2]
        captured["driver_obj"] = driver
        captured["context_obj"] = context
        records = driver.execution_records()
        if failure_point != "none" and legacy_id and records and not seeded_legacy:
            extra = records[0].tool_calls[0].result["retrieval_results"][0]["metadata"]["extra"]
            async with rig.db.transaction() as session:
                session.add(ArtifactModel(
                    artifact_id="art_probe_legacy", run_id=rig.id, relative_path=extra["artifact_path"],
                    mime_type="application/json", size_bytes=int(extra["artifact_size_bytes"]),
                    sha256=extra["artifact_sha256"], created_at=utc_now_iso(),
                ))
            seeded_legacy = True
        try:
            return await commit(*args, **kwargs)
        except RuntimeError as exc:
            expected_error = {
                "checkpoint": "injected Runtime action checkpoint failure",
                "broadcast": "injected post-commit broadcast failure",
            }.get(failure_point)
            if expected_error is None or str(exc) != expected_error:
                raise
            captured["fault"] = str(exc)
            raise

    monkeypatch.setattr(runtime, "_commit_coreact_step", track_commit)
    final = await runtime.execute_run(rig.id)

    if failure_point != "none":
        assert final.status is RunStatus.FAILED
        assert checkpoint_faulted and captured.get("fault") and seeded_legacy is legacy_id
        captured["driver"] = captured["driver_obj"].snapshot()
        captured["context"] = captured["context_obj"].model_dump(mode="json")
        checkpoint = await runtime.checkpoints.repository.latest(rig.id)
        durable_state = json.loads(checkpoint.state_json)
        durable_loop = durable_state["workflow_state"]["coreact"]
        live_loop = captured["driver"]["coreact"]
        for field in (
            "committed_action_attempts", "committed_action_ids", "pending_batch",
            "pending_action", "attempt_settlements",
        ):
            assert live_loop[field] == durable_loop[field], field
        async with rig.db.sessions() as session:
            calls = list(await session.scalars(select(ToolCallModel).where(ToolCallModel.run_id == rig.id)))
            evidence_rows = list(await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id)))
            artifacts = list(await session.scalars(select(ArtifactModel).where(ArtifactModel.run_id == rig.id)))
            terminal_proofs = list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == rig.id, RunEventModel.event_type == "coreact.tool_terminal",
            )))
        if failure_point == "checkpoint":
            assert len(live_loop["pending_batch"]) == 1
            assert live_loop["committed_action_attempts"] == []
            assert captured["context"]["workflow_state"]["coreact"]["pending_batch"] == live_loop["pending_batch"]
            assert calls == [] and evidence_rows == [] and terminal_proofs == []
            assert [item.artifact_id for item in artifacts] == (["art_probe_legacy"] if legacy_id else [])
        else:
            assert live_loop["pending_batch"] == []
            assert len(live_loop["committed_action_attempts"]) == 1
            assert len(calls) == len(evidence_rows) == len(artifacts) == len(terminal_proofs) == 1
            assert json.loads(terminal_proofs[0].payload_json)["l1_hash"] == _terminal_row_hash(calls[0])
            assert calls[0].status == "completed"
            expected_committed_id = "art_probe_legacy" if legacy_id else (
                "art_" + hashlib.sha256(
                    f"{artifacts[0].relative_path}:{artifacts[0].sha256}".encode()
                ).hexdigest()[:32]
            )
            assert artifacts[0].artifact_id == expected_committed_id
            assert evidence_rows[0].artifact_id == expected_committed_id
            assert json.loads(calls[0].result_json)["retrieval_results"][0]["metadata"]["extra"]["artifact_id"] == expected_committed_id
        expected_artifact_id = "art_probe_legacy" if legacy_id else (
            artifacts[0].artifact_id if failure_point == "broadcast" else None
        )
        failed_record = captured["driver"]["state"]["execution_records"][0]
        failed_call = failed_record["tool_calls"][0]
        extra = failed_call["result"]["retrieval_results"][0]["metadata"]["extra"]
        default_id = "art_" + hashlib.sha256(
            f"{extra['artifact_path']}:{extra['artifact_sha256']}".encode()
        ).hexdigest()[:32]
        assert extra["artifact_id"] == (expected_artifact_id if failure_point == "broadcast" else default_id)
        assert TavilyProvider.has_current_artifact_proof(
            artifact_store=runtime.artifact_store, run_id=rig.id, tool_call_id=failed_call["tool_call_id"],
            relative_path=extra["artifact_path"], sha256=extra["artifact_sha256"], artifact_id=default_id,
        ) is (failure_point == "checkpoint")
        return

    async with rig.db.sessions() as session:
        artifacts = list(await session.scalars(select(ArtifactModel).where(
            ArtifactModel.run_id == rig.id, ArtifactModel.relative_path.like(f"{rig.id}/tavily/%"),
        )))
        tool_calls = list(await session.scalars(select(ToolCallModel).where(ToolCallModel.run_id == rig.id)))
        evidence_rows = list(await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id)))
    checkpoint = await runtime.checkpoints.repository.latest(rig.id)
    failed_row = await rig.runs.get(rig.id)
    assert final.status is RunStatus.COMPLETED, (failed_row.error_code, failed_row.error_message, phases, rig.counts)
    assert "provider" in phases and "register" in phases
    assert len(commit_calls) >= 2
    assert artifacts and tool_calls and evidence_rows
    expected_artifact_id = "art_probe_legacy" if legacy_id else artifacts[0].artifact_id
    assert all(item.artifact_id == expected_artifact_id for item in artifacts)
    assert all(item.status == "completed" for item in tool_calls)
    assert all(
        json.loads(item.result_json)["retrieval_results"][0]["metadata"]["extra"]["artifact_id"] == expected_artifact_id
        for item in tool_calls
    )
    assert all(item.artifact_id == expected_artifact_id for item in evidence_rows)
    def artifact_refs(value, location=()):
        if isinstance(value, dict):
            if "artifact_path" in value:
                yield location, (value["artifact_path"], value["artifact_sha256"], value["artifact_id"])
            for key, child in value.items():
                yield from artifact_refs(child, (*location, key))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                yield from artifact_refs(child, (*location, index))

    checkpoint_state = json.loads(checkpoint.state_json)["workflow_state"]["state"]
    refs = dict(artifact_refs(checkpoint_state))
    for prefix in (
        ("execution_records", 0, "evidence"),
        ("execution_records", 0, "tool_calls"),
        ("execution_context", "retrieval_cache"),
        ("execution_context", "intermediate_results"),
        ("execution_context", "evidence_registry", "tracker", "state"),
        ("execution_context", "evidence_registry", "tracker", "_instance"),
    ):
        assert any(location[:len(prefix)] == prefix for location in refs), prefix
    assert set(refs.values()) == {(artifacts[0].relative_path, artifacts[0].sha256, expected_artifact_id)}, refs
    if legacy_id:
        assert artifacts[0].artifact_id != "art_" + hashlib.sha256(
            f"{artifacts[0].relative_path}:{artifacts[0].sha256}".encode()
        ).hexdigest()[:32]


@pytest.mark.asyncio
async def test_terminal_l1_replay_cannot_register_an_orphan_artifact(rig, tmp_path):
    from datetime import datetime, timedelta, timezone
    from deepresearch_agent.agents.multi_agent.core.execution_record import ExecutionMetadata, ExecutionRecord, ToolCall
    from deepresearch_agent.agents.multi_agent.core.retrieval_result import RetrievalMetadata, RetrievalResult
    from deepresearch_agent.harness.contracts import SourceMode
    from deepresearch_agent.retrieval.base import ToolCallContext
    from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    context.status = RunStatus.EXECUTING
    task_id, call_id = "tg1_orphan_l1", "call-r29-orphan-a1"
    provider = TavilyProvider(api_key="offline-placeholder", client=object(), artifact_store=runtime.artifact_store, cache_dir=tmp_path / "orphan-cache")
    reference = provider._store_raw(
        ToolCallContext(run_id=rig.id, task_id=task_id, tool_call_id=call_id, source_mode=SourceMode.WEB),
        {"results": [{"url": "https://example.com/", "content": "orphan"}]},
    )
    result = RetrievalResult(
        granularity="DO", evidence="orphan", source="tavily_search", source_mode="web", score=0.9,
        metadata=RetrievalMetadata(
            source_id="https://example.com/", source_type="webpage", url="https://example.com/",
            content_hash=hashlib.sha256(b"orphan").hexdigest(), extra={**reference, "content_truncated": False},
        ),
    )
    call_result = {"provider": "tavily_search", "retrieval_results": [result.to_dict()]}
    call = ToolCall(tool_name="web_search", tool_call_id=call_id, source_mode="web", args={"query": "q"}, result=call_result)
    record = ExecutionRecord(task_id=task_id, session_id=context.session_id, worker_type="test", inputs={}, tool_calls=[call], evidence=[result], metadata=ExecutionMetadata(worker_type="test", environment={}))

    class Driver:
        def execution_records(self): return [record]
        def evidence_results(self): return [(task_id, call_id, "tavily_search", result)]
        def snapshot(self): return {"coreact": {}}
        def plan_record(self): return None

    expires = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    async with rig.db.transaction() as session:
        await session.execute(update(RunModel).where(RunModel.run_id == rig.id).values(
            status="executing", current_stage="executing", lease_owner="orphan-replay", lease_expires_at=expires,
        ))
        session.add(PlanModel(plan_id="plan_orphan_l1", run_id=rig.id, version=1, status="executing", plan_json="{}", created_at=utc_now_iso(), updated_at=utc_now_iso()))
        session.add(TaskModel(task_id=task_id, run_id=rig.id, plan_id="plan_orphan_l1", task_type="web_search", source_mode="web", status="completed", task_json="{}", created_at=utc_now_iso(), updated_at=utc_now_iso()))
        session.add(ToolCallModel(
            tool_call_id=call_id, run_id=rig.id, task_id=task_id, tool_name="web_search", source_mode="web",
            status="completed", args_json=json_text(call.args), result_json=json_text(call_result),
            created_at=utc_now_iso(), completed_at=utc_now_iso(),
        ))
    with pytest.raises(AppError) as exc:
        await runtime._commit_coreact_step(context, Driver(), BudgetManager(BudgetLimits()), owner="orphan-replay")
    assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    assert exc.value.message == "终态 L1 引用的 Artifact 未登记或不一致"
    call.result["retrieval_results"][0]["metadata"]["extra"] = {}
    with pytest.raises(AppError) as missing_ref:
        await runtime._commit_coreact_step(context, Driver(), BudgetManager(BudgetLimits()), owner="orphan-replay")
    assert missing_ref.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    async with rig.db.sessions() as session:
        assert await session.scalar(select(ArtifactModel).where(ArtifactModel.relative_path == reference["artifact_path"])) is None
        assert await session.get(ToolCallModel, call_id) is not None


@pytest.mark.asyncio
async def test_initial_artifact_registration_rejects_metadata_without_provider_capability(rig, tmp_path):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from deepresearch_agent.agents.multi_agent.core.execution_record import ExecutionMetadata, ExecutionRecord, ToolCall
    from deepresearch_agent.agents.multi_agent.core.retrieval_result import RetrievalMetadata, RetrievalResult

    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    context.status = RunStatus.EXECUTING
    task_id, call_id = "tg1_untrusted_art", "call-r29-untrusted-a1"
    raw = json.dumps({"results": [{"url": "https://example.com/", "content": "untrusted"}]}, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    digest = hashlib.sha256(raw).hexdigest()
    path = f"{rig.id}/tavily/{call_id}/{digest[:16]}.json"
    stored = runtime.artifact_store.write_immutable_bytes(path, raw, sha256=digest, content_proof_version="tavily_v1")
    extra = {"artifact_id": stored.artifact_id, "artifact_path": path, "artifact_sha256": digest, "content_proof_version": "tavily_v1"}
    result = RetrievalResult(
        granularity="DO", evidence="untrusted", source="tavily_search", source_mode="web", score=0.9,
        metadata=RetrievalMetadata(source_id="https://example.com/", source_type="webpage", url="https://example.com/", extra=extra),
    )
    call = ToolCall(tool_name="web_search", tool_call_id=call_id, source_mode="web", args={"query": "q"},
                    result={"provider": "tavily_search", "retrieval_results": [result.to_dict()]})
    record = ExecutionRecord(task_id=task_id, session_id=context.session_id, worker_type="test", inputs={}, tool_calls=[call], evidence=[result], metadata=ExecutionMetadata(worker_type="test", environment={}))

    class Driver:
        def execution_records(self): return [record]
        def evidence_results(self): return [(task_id, call_id, "tavily_search", result)]
        def snapshot(self): return {"coreact": {}}
        def plan_record(self): return None

    expires = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
    async with rig.db.transaction() as session:
        await session.execute(update(RunModel).where(RunModel.run_id == rig.id).values(status="executing", current_stage="executing", lease_owner="untrusted-artifact", lease_expires_at=expires))
        session.add(PlanModel(plan_id="plan_untrusted_art", run_id=rig.id, version=1, status="executing", plan_json="{}", created_at=utc_now_iso(), updated_at=utc_now_iso()))
        session.add(TaskModel(task_id=task_id, run_id=rig.id, plan_id="plan_untrusted_art", task_type="web_search", source_mode="web", status="running", task_json="{}", created_at=utc_now_iso(), updated_at=utc_now_iso()))
    with pytest.raises(AppError) as exc:
        await runtime._commit_coreact_step(context, Driver(), BudgetManager(BudgetLimits()), owner="untrusted-artifact")
    assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED
    async with rig.db.sessions() as session:
        assert await session.scalar(select(ArtifactModel).where(ArtifactModel.relative_path == path)) is None
        assert await session.get(ToolCallModel, call_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["same-url-two-bodies", "tampered-prefix", "non-json", "missing-artifact"])
async def test_l1_recovery_reconstructs_trusted_raw_evidence_exactly(rig, tmp_path, case):
    from types import SimpleNamespace
    from deepresearch_agent.harness.runtime_persistence import RuntimePersistMixin
    from deepresearch_agent.persistence.repositories.trajectory import compact_task_id
    from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    context.plan_version = 1
    task_id = compact_task_id(rig.id, 1, 27)
    call_id = f"call-{rig.id}-{task_id}-a1"
    raw = {"results": [
        {"url": "https://example.com/same", "title": "A", "raw_content": "a" * 12010, "score": 0.9},
        {"url": "https://example.com/same", "title": "B", "raw_content": "b" * 12020, "score": 0.8},
    ]}
    raw_content = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    provider = TavilyProvider(api_key="offline-placeholder", client=object(), artifact_store=runtime.artifact_store, cache_dir=tmp_path / "recovery-cache")
    if case == "non-json":
        raw_content = b"not-json"
    digest = hashlib.sha256(raw_content).hexdigest()
    path = f"{rig.id}/tavily/{call_id}/{digest[:16]}.json"
    artifact_id = "art_" + hashlib.sha256(f"{path}:{digest}".encode()).hexdigest()[:32]
    if case == "missing-artifact":
        results = provider._map_results(raw, artifact=None, query="q")
    else:
        runtime.artifact_store.write_immutable_bytes(path, raw_content, sha256=digest, content_proof_version="tavily_v1")
        reference = {
            "artifact_id": artifact_id, "artifact_path": path, "artifact_sha256": digest,
            "content_proof_version": "tavily_v1", "artifact_size_bytes": str(len(raw_content)),
        }
        results = provider._map_results(raw, artifact=reference, query="q")
    if case == "tampered-prefix":
        results[0].evidence = "z" * 12000

    entries = [result.to_dict() for result in results]
    result_json = {"provider": "tavily_search", "source_mode": "web", "retrieval_results": entries}
    now = utc_now_iso()
    async with rig.db.transaction() as session:
        session.add(PlanModel(plan_id="plan_raw_proof", run_id=rig.id, version=1, status="executing", plan_json="{}", created_at=now, updated_at=now))
        session.add(TaskModel(task_id=task_id, run_id=rig.id, plan_id="plan_raw_proof", task_type="web_search", source_mode="web", status="running", task_json=json_text({"task_id": task_id, "task_type": "web_search", "source_mode": "web", "description": "q", "parameters": {"query": "q"}}), created_at=now, updated_at=now))
        session.add(ToolCallModel(
            tool_call_id=call_id, run_id=rig.id, task_id=task_id, tool_name="web_search", source_mode="web",
            status="completed", args_json=json_text({"query": "q"}), result_json=json_text(result_json),
            created_at=now, completed_at=now,
        ))
        if case != "missing-artifact":
            session.add(ArtifactModel(
                artifact_id=artifact_id, run_id=rig.id, relative_path=path, mime_type="application/json",
                size_bytes=len(raw_content), sha256=digest, created_at=now,
            ))

    task = TaskNode(task_id=task_id, task_type="web_search", source_mode="web", description="q", parameters={"query": "q"})
    pending = PendingAction(
        task=task.model_dump(mode="json"),
        rubric=build_task_rubric(task_id, description="q", source_mode="web", min_evidence=0).model_dump(mode="json"),
        attempt=1, plan_generation=1,
        verifier_policy={"mode": "deterministic", "verifier_version": "coreact_verifier_v1", "semantic_allowed": False, "semantic_required": False, "rubric_semantic_check": False},
    )
    driver = SimpleNamespace(coreact_loop=CoreActLoopState(pending_batch=[pending]), state=None)
    if case == "same-url-two-bodies":
        await RuntimePersistMixin._recover_partial_attempts(runtime, context, driver)
        recovered = driver._recovered_attempts[pending.attempt_key]
        assert len(recovered.evidence) == 2
        assert {item.metadata.content_hash for item in recovered.evidence} == {
            hashlib.sha256(("a" * 12010).encode()).hexdigest(),
            hashlib.sha256(("b" * 12020).encode()).hexdigest(),
        }
        assert all(len(item.evidence) == 12000 for item in recovered.evidence)
    else:
        with pytest.raises(AppError) as exc:
            await RuntimePersistMixin._recover_partial_attempts(runtime, context, driver)
        assert exc.value.code is ErrorCode.ARTIFACT_INTEGRITY_FAILED


@pytest.mark.asyncio
@pytest.mark.parametrize("remaining", [None, 0, 1, 2])
async def test_observed_unknown_rejects_context_marker_subset_of_latest_checkpoint(
    rig, tmp_path, observed_read_only, remaining,
):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2)
    markers = context.workflow_state["coreact"]["observed_unknowns"]
    if remaining is None:
        context.workflow_state.pop("coreact")
    else:
        context.workflow_state["coreact"]["observed_unknowns"] = markers[:remaining]

    if remaining == 2:
        preview = await observed_read_only(runtime, context)
        assert [entry["marker"] for entry in preview["items"]] == markers
    else:
        with pytest.raises(AppError):
            await observed_read_only(runtime, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["trusted", "reporting-committed-marked", "not-act"])
async def test_observed_unknown_rejects_non_intent_historical_anchor(rig, tmp_path, observed_read_only, case):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2)
    loop = context.workflow_state["coreact"]
    loop["observed_unknowns"] = loop["observed_unknowns"][1:]
    loop["committed_action_attempts"] = ["action_tg1_unknown_pf_0#a1"]
    await _append_observed_batch_history(rig, context, loop["committed_action_attempts"])

    if case == "trusted":
        preview = await observed_read_only(runtime, context)
        assert [entry["batch_pos"] for entry in preview["items"]] == [1]
        return

    async with rig.db.transaction() as session:
        checkpoints = list(await session.scalars(select(CheckpointModel).where(
            CheckpointModel.run_id == rig.id,
        ).order_by(CheckpointModel.version)))
        for index, anchor in enumerate(checkpoints[:-1]):
            state = json.loads(anchor.state_json)
            anchor_loop = state["workflow_state"]["coreact"]
            if case == "reporting-committed-marked":
                # Keep commit history monotonic so only the invalid anchor distinguishes it.
                anchor_loop["committed_action_attempts"] = loop["committed_action_attempts"]
                if index == 0:
                    anchor_loop["observed_unknowns"] = loop["observed_unknowns"]
                    state["status"] = "reporting"
                    anchor.stage = "reporting"
            elif index == 0 and case == "not-act":
                anchor_loop["phase"] = "decide"
            anchor.state_json = json_text(state)
            anchor.state_hash = hashlib.sha256(anchor.state_json.encode("utf-8")).hexdigest()

    with pytest.raises(AppError):
        await observed_read_only(runtime, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", [None, "tg1_unknown_pf_1", "tg1_unknown_pf_0"])
async def test_observed_unknown_rejects_conflicting_duplicate_evidence_first_write(
    rig, tmp_path, observed_read_only, writer,
):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, count=2, shared_url=True)
    loop = context.workflow_state["coreact"]
    loop["observed_unknowns"] = loop["observed_unknowns"][1:]
    loop["committed_action_attempts"] = ["action_tg1_unknown_pf_0#a1"]
    await _append_observed_batch_history(rig, context, loop["committed_action_attempts"])
    async with rig.db.sessions() as session:
        saved = await session.scalar(select(EvidenceModel).where(EvidenceModel.run_id == rig.id))
    if writer is None:
        preview = await observed_read_only(runtime, context)
        assert preview["items"][0]["verdict_ledger_ids"] == [saved.evidence_id]
        return
    async with rig.db.transaction() as session:
        session.add(RunEventModel(
            run_id=rig.id, event_type="evidence.added", stage="executing",
            payload_json=json_text({"task_id": writer, "evidence_id": saved.evidence_id,
                                    "source_mode": saved.source_mode}),
            schema_version=1, created_at=utc_now_iso(),
        ))

    with pytest.raises(AppError):
        await observed_read_only(runtime, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["terminal", "intent-fault", "unknown"])
async def test_real_runtime_commits_dispatch_proof_before_execution(rig, monkeypatch, observed_read_only, boundary):
    import asyncio

    from deepresearch_agent.persistence.repositories import EventRepository

    runtime = rig.runtime()
    main_loop = asyncio.get_running_loop()
    original_execute = rig.orchestrator.execute_action
    original_append = EventRepository.append_in_transaction
    intent_ids = []
    failed_checkpoint_ids = []

    async def append(session, data):
        row = await original_append(session, data)
        if boundary == "intent-fault" and data.event_type == "coreact.dispatch_intent":
            failed_checkpoint_ids.append(data.payload["checkpoint_id"])
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "injected intent event failure")
        return row

    async def read_before_tool(task):
        async with rig.db.sessions() as session:
            intents = list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == rig.id, RunEventModel.event_type == "coreact.dispatch_intent",
            )))
            for event_row in intents:
                payload = json.loads(event_row.payload_json)
                member = next((item for item in payload["members"] if item["task_id"] == task.task_id), None)
                if member is None:
                    continue
                checkpoint = await session.get(CheckpointModel, payload["checkpoint_id"])
                assert checkpoint.version == payload["checkpoint_version"]
                assert checkpoint.state_hash == payload["checkpoint_hash"]
                state = json.loads(checkpoint.state_json)
                pending = state["workflow_state"]["coreact"]["pending_batch"]
                assert payload["run_id"] == rig.id
                assert payload["plan_generation"] == state["plan_version"]
                assert payload["batch_id"] == pending[0]["batch_id"]
                assert member["request_hash"] == canonical_sha256(task.parameters)
                assert [item["task_id"] for item in payload["members"]] == [item["task"]["task_id"] for item in pending]
                assert [item["position"] for item in payload["members"]] == list(range(len(pending)))
                assert not list(await session.scalars(select(ToolCallModel).where(ToolCallModel.task_id == task.task_id)))
                intent_ids.append(event_row.event_id)

    def execute(state, task, **kwargs):
        asyncio.run_coroutine_threadsafe(read_before_tool(task), main_loop).result(timeout=5)
        success, error, record = original_execute(state, task, **kwargs)
        if boundary == "unknown":
            record.metadata.environment["dispatch_provenance"] = "unknown"
            return False, "offline dispatch outcome unknown", record
        return success, error, record

    monkeypatch.setattr(EventRepository, "append_in_transaction", staticmethod(append))
    monkeypatch.setattr(rig.orchestrator, "execute_action", execute)
    result = await runtime.execute_run(rig.id)
    if boundary != "intent-fault":
        run = await rig.runs.get(rig.id)
        assert rig.counts["tool"] > 0, (result.status, run.error_code, run.error_message)
    if boundary == "unknown":
        assert len(intent_ids) == rig.counts["tool"] == 1
        latest = await runtime.checkpoints.repository.latest(rig.id)
        markers = json.loads(latest.state_json)["workflow_state"]["coreact"]["observed_unknowns"]
        assert markers and result.workflow_state["coreact"]["observed_unknowns"] == markers
        async with rig.db.sessions() as session:
            for model in (ToolCallModel, EvidenceModel):
                assert not list(await session.scalars(select(model).where(model.run_id == rig.id)))
            assert not list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == rig.id, RunEventModel.event_type == "coreact.tool_terminal",
            )))
        with pytest.raises(AppError):
            await observed_read_only(runtime, result)
        restarted = await rig.runtime().execute_run(rig.id)
        assert rig.counts["tool"] == 1
        assert restarted.workflow_state["coreact"]["observed_unknowns"] == markers
        after = await runtime.checkpoints.repository.latest(rig.id)
        assert after.checkpoint_id == latest.checkpoint_id and after.state_hash == latest.state_hash
        return
    async with rig.db.sessions() as session:
        terminals = list(await session.scalars(select(RunEventModel).where(
            RunEventModel.run_id == rig.id, RunEventModel.event_type == "coreact.tool_terminal",
        )))
        if boundary == "intent-fault":
            assert rig.counts["tool"] == 0
            assert len(failed_checkpoint_ids) == 1
            assert await session.get(CheckpointModel, failed_checkpoint_ids[0]) is None
            assert not terminals
            assert not list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == rig.id, RunEventModel.event_type == "coreact.dispatch_intent",
            )))
            return
        assert len(intent_ids) == len(terminals) == rig.counts["tool"] > 0
        for terminal in terminals:
            payload = json.loads(terminal.payload_json)
            assert payload["intent_event_id"] in intent_ids
            assert payload["intent_event_id"] < terminal.event_id
            row = await session.get(ToolCallModel, payload["tool_call_id"])
            assert row.status == "completed"
            assert payload["l1_hash"] == _terminal_row_hash(row)


def _terminal_row_hash(row):
    return canonical_sha256({name: getattr(row, name) for name in (
        "run_id", "task_id", "tool_call_id", "tool_name", "source_mode", "args_json",
        "status", "result_json", "error_code",
    )})


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "legacy", "missing-intent", "missing-terminal", "late-intent", "wrong-request", "wrong-checkpoint",
    "wrong-terminal", "duplicate-intent", "duplicate-terminal", "trusted",
])
async def test_observed_unknown_requires_ordered_dispatch_proof(rig, tmp_path, observed_read_only, case):
    runtime, context = await _seed_proven_observed_unknown_batch(rig, tmp_path, dispatch_proof=case != "legacy")
    async with rig.db.transaction() as session:
        rows = list(await session.scalars(select(RunEventModel).where(
            RunEventModel.run_id == rig.id,
            RunEventModel.event_type.in_(("coreact.dispatch_intent", "coreact.tool_terminal")),
        ).order_by(RunEventModel.event_id)))
        if case != "legacy":
            intent, terminal = rows
            if case == "missing-intent":
                await session.delete(intent)
            elif case == "missing-terminal":
                await session.delete(terminal)
            elif case == "late-intent":
                payload = json.loads(terminal.payload_json)
                payload["intent_event_id"] = terminal.event_id + 1
                terminal.payload_json = json_text(payload)
                await session.delete(intent)
                session.add(RunEventModel(
                    event_id=payload["intent_event_id"], run_id=rig.id, event_type=intent.event_type,
                    stage=intent.stage, payload_json=intent.payload_json, created_at=intent.created_at,
                ))
            elif case == "wrong-request":
                payload = json.loads(intent.payload_json)
                payload["members"][0]["request_hash"] = "0" * 64
                intent.payload_json = json_text(payload)
            elif case == "wrong-checkpoint":
                payload = json.loads(intent.payload_json)
                payload["checkpoint_hash"] = "0" * 64
                intent.payload_json = json_text(payload)
            elif case == "wrong-terminal":
                payload = json.loads(terminal.payload_json)
                payload["l1_hash"] = "0" * 64
                terminal.payload_json = json_text(payload)
            elif case in {"duplicate-intent", "duplicate-terminal"}:
                original = intent if case == "duplicate-intent" else terminal
                session.add(RunEventModel(run_id=rig.id, event_type=original.event_type, stage=original.stage,
                                          payload_json=original.payload_json, created_at=original.created_at))
    if case == "trusted":
        # A host clock change is immaterial to the fenced local write ordering.
        async with rig.db.transaction() as session:
            await session.execute(update(ToolCallModel).where(ToolCallModel.run_id == rig.id).values(
                created_at="2020-01-01T00:00:00+00:00", completed_at="2020-01-01T00:00:01+00:00",
            ))
            await session.execute(update(CheckpointModel).where(CheckpointModel.run_id == rig.id).values(
                created_at="2020-01-01T00:00:02+00:00",
            ))
        assert len((await observed_read_only(runtime, context))["items"]) == 1
    else:
        with pytest.raises(AppError):
            await observed_read_only(runtime, context)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_unknown", [False, True], ids=["normal", "unknown"])
async def test_real_runtime_freezes_correction_before_attempt_two(rig, monkeypatch, retry_unknown):
    import asyncio

    from deepresearch_agent.harness import coreact_loop
    from deepresearch_agent.harness.coreact_verifier import CoreActVerifier
    from deepresearch_agent.harness.dedupe import query_dedupe_key
    from test_coreact_e2e import action_by_id, ready

    monkeypatch.setattr(coreact_loop, "COREACT_MAX_PARALLEL", 2)
    monkeypatch.setattr(coreact_loop, "COREACT_SEMANTIC_ENABLED", False)
    seed_query = "企业资料 覆盖范围"
    initial_query = "检索增强 基础概念"
    corrected_query = "知识融合 外部文档索引"

    def seed_prior_batch(_state, result):
        nodes = result.plan_spec.task_graph.nodes
        for node in nodes:
            node.depends_on = ["plan_seed"]
        nodes.insert(0, TaskNode(
            task_id="plan_seed", task_type="web_search", source_mode="web",
            description=seed_query, parameters={"query": seed_query},
        ))

    rig.orchestrator.mutate = seed_prior_batch
    rig.orchestrator.controller_model.answers[:] = [
        action_by_id("plan_1", seed_query), action_by_id("plan_1", initial_query),
        action_by_id(None, corrected_query), ready(),
    ]
    runtime = rig.runtime()
    main_loop = asyncio.get_running_loop()
    original_execute = rig.orchestrator.execute_action
    original_verify = CoreActVerifier.verify
    verdict_inputs = []
    query_inputs = []
    boundaries = []

    def verify(self, **kwargs):
        verdict = original_verify(self, **kwargs)
        evidence_by_id = {
            item.result_id: (item.metadata.source_id, hashlib.sha256(str(item.evidence).encode()).hexdigest())
            for record in kwargs["records"] for item in record.evidence
        }
        verdict_inputs.append((verdict, set(kwargs["ledger_ids"]), evidence_by_id))
        query_inputs.append(set(kwargs["executed_queries"]))
        return verdict

    async def read_retry_boundary():
        async with rig.db.sessions() as session:
            intents = list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == rig.id, RunEventModel.event_type == "coreact.dispatch_intent",
            ).order_by(RunEventModel.event_id)))
            checkpoint = await runtime.checkpoints.repository.latest(rig.id)
            initial_checkpoint = await session.get(CheckpointModel, json.loads(intents[1].payload_json)["checkpoint_id"])
            calls = list(await session.scalars(select(ToolCallModel).where(ToolCallModel.run_id == rig.id)))
            evidence = list(await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id)))
            terminals = list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == rig.id, RunEventModel.event_type == "coreact.tool_terminal",
            ).order_by(RunEventModel.event_id)))
            return checkpoint, initial_checkpoint, intents, calls, evidence, terminals

    def execute(state, task, **kwargs):
        if task.attempt == 2:
            boundaries.append(asyncio.run_coroutine_threadsafe(read_retry_boundary(), main_loop).result(timeout=5))
        success, error, record = original_execute(state, task, **kwargs)
        if task.attempt == 1 and task.parameters["query"] == initial_query:
            record.evidence.clear()
        if task.attempt == 2 and retry_unknown:
            record.metadata.environment["dispatch_provenance"] = "unknown"
            return False, "offline correction outcome unknown", record
        return success, error, record

    monkeypatch.setattr(CoreActVerifier, "verify", verify)
    monkeypatch.setattr(rig.orchestrator, "execute_action", execute)
    result = await runtime.execute_run(rig.id)
    run = await rig.runs.get(rig.id)
    assert len(boundaries) == 1, (result.status, run.error_code, run.error_message, rig.counts)
    checkpoint, initial_checkpoint, intents, initial_calls, initial_evidence, terminals = boundaries[0]
    retry_snapshot = json.loads(checkpoint.state_json)["workflow_state"]
    retry_loop = retry_snapshot["coreact"]
    initial_loop = json.loads(initial_checkpoint.state_json)["workflow_state"]["coreact"]
    assert len(initial_loop["pending_batch"]) == 2
    first, second = initial_loop["pending_batch"]
    retry = retry_loop["pending_action"]
    assert retry["attempt"] == 2
    assert retry["task"]["parameters"]["query"] == corrected_query
    for field in (
        "batch_id", "batch_pos", "plan_generation", "batch_executed_queries",
        "batch_prior_ledger_ids", "verifier_policy", "rubric", "guidance", "pre_verification",
    ):
        assert retry[field] == first[field], field
    first_key, second_key = [f"action_{item['task']['task_id']}#a1" for item in (first, second)]
    retry_key = first_key.replace("#a1", "#a2")
    assert len(intents) == 3
    seed_intent, initial_intent, retry_intent = [json.loads(row.payload_json) for row in intents]
    seed_member, = seed_intent["members"]
    committed_keys = [seed_member["attempt_key"], first_key, second_key]
    assert retry_loop["committed_action_attempts"] == committed_keys
    assert set(retry_loop["attempt_settlements"]) == set(committed_keys)
    assert retry_intent["checkpoint_id"] == checkpoint.checkpoint_id
    assert retry_intent["checkpoint_version"] == checkpoint.version
    assert retry_intent["checkpoint_hash"] == checkpoint.state_hash
    assert retry_intent["batch_id"] == initial_intent["batch_id"] == first["batch_id"]
    member, = retry_intent["members"]
    assert member["attempt_key"] == retry_key and member["position"] == first["batch_pos"]
    assert member["request_hash"] == canonical_sha256(retry["task"]["parameters"])
    assert member["frozen_hash"] == canonical_sha256(retry)
    known_calls = [seed_member["tool_call_id"], *[m["tool_call_id"] for m in initial_intent["members"]]]
    assert {call.tool_call_id for call in initial_calls} == set(known_calls)
    assert all(call.status == "completed" for call in initial_calls)
    assert [json.loads(row.payload_json)["tool_call_id"] for row in terminals] == known_calls
    assert terminals[-1].event_id < intents[-1].event_id

    # Compare the actual verifier inputs with the ledger prefix recoverable from SQLite.
    # The ledger assigns IDs to newly merged provider evidence during each action commit.
    evidence_by_content = {(row.source_id, row.content_hash): row.evidence_id for row in initial_evidence}
    prefix = set(first["batch_prior_ledger_ids"])
    assert prefix == {row.evidence_id for row in initial_evidence if row.tool_call_id == seed_member["tool_call_id"]}
    assert len(prefix) == 1 and len(initial_evidence) == 2
    frozen_queries = set(first["batch_executed_queries"])
    assert query_dedupe_key("web_search", seed_query) in frozen_queries
    assert query_inputs[1:3] == [frozen_queries, frozen_queries]
    records = {record["record_id"]: record for record in retry_snapshot["state"]["execution_records"]}
    for index, (key, expected_passed) in enumerate(((first_key, False), (second_key, True)), start=1):
        verdict, live_ledger_ids, current_evidence = verdict_inputs[index]
        settlement = retry_loop["attempt_settlements"][key]
        assert verdict.passed is expected_passed
        assert settlement["verdict"] == verdict.model_dump(mode="json")
        record = records[settlement["record_id"]]
        assert record["task_id"] == verdict.task_id
        mapped_ids = {evidence_by_content[identity] for identity in current_evidence.values()}
        assert {entry["result_id"] for entry in record["evidence"]} == mapped_ids
        assert {row.evidence_id for row in initial_evidence if row.task_id == verdict.task_id} == mapped_ids
        assert live_ledger_ids == prefix | current_evidence.keys()
        prefix.update(mapped_ids)
    assert prefix == {row.evidence_id for row in initial_evidence}

    final_loop = result.workflow_state["coreact"]
    assert rig.counts["tool"] == 4
    if not retry_unknown:
        assert result.status is RunStatus.COMPLETED
        assert final_loop["observed_unknowns"] == []
        assert len(verdict_inputs) == 4
        verdict, live_ledger_ids, current_evidence = verdict_inputs[3]
        assert verdict.attempt == 2 and verdict.passed is True
        assert query_inputs[3] == frozen_queries
        assert live_ledger_ids == prefix | current_evidence.keys()
        assert final_loop["attempt_settlements"][retry_key]["verdict"] == verdict.model_dump(mode="json")
    else:
        assert len(verdict_inputs) == 3
        assert final_loop["pending_batch"] == [retry] and final_loop["pending_action"] == retry

    assert retry_loop["pending_batch"] == [retry]
    assert {item["result_id"] for record in records.values() for item in record["evidence"]} == prefix
    assert all(call["tool_call_id"] != member["tool_call_id"]
               for record in records.values() for call in record["tool_calls"])
    if not retry_unknown:
        return

    assert retry_key not in final_loop["attempt_settlements"]
    assert retry_key not in final_loop["committed_action_attempts"]
    markers = final_loop["observed_unknowns"]
    assert len(markers) == 1 and markers[0]["attempt"] == 2
    assert markers[0]["query_fingerprint"] == canonical_sha256(retry["task"]["parameters"])
    assert result.status is RunStatus.EXECUTING
    async with rig.db.sessions() as session:
        calls = list(await session.scalars(select(ToolCallModel).where(ToolCallModel.run_id == rig.id)))
        evidence = list(await session.scalars(select(EvidenceModel).where(EvidenceModel.run_id == rig.id)))
        terminals = list(await session.scalars(select(RunEventModel).where(
            RunEventModel.run_id == rig.id, RunEventModel.event_type == "coreact.tool_terminal",
        )))
    assert len(calls) == len(terminals) == 3
    assert all(call.tool_call_id.endswith("-a1") for call in calls)
    assert {row.evidence_id for row in evidence} == prefix
    before = await runtime.checkpoints.repository.latest(rig.id)
    durable_loop = json.loads(before.state_json)["workflow_state"]["coreact"]
    assert durable_loop == final_loop
    counts = rig.counts.copy()
    restarted = await rig.runtime().execute_run(rig.id)
    after = await runtime.checkpoints.repository.latest(rig.id)
    assert restarted.workflow_state["coreact"] == durable_loop
    assert rig.counts == counts
    assert (after.checkpoint_id, after.state_hash) == (before.checkpoint_id, before.state_hash)
