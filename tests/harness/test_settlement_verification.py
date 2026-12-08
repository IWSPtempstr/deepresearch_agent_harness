from deepresearch_agent.persistence.repositories.trajectory import compact_task_id


def test_r29_compact_task_allocator_is_stable_and_bounded():
    first = compact_task_id("run-a", 3, 0)
    assert first == compact_task_id("run-a", 3, 0)
    assert first != compact_task_id("run-a", 4, 0)
    assert first != compact_task_id("run-b", 3, 0)
    assert len(first) <= 64



import pytest
from sqlalchemy import select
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
from deepresearch_agent.persistence.models import CheckpointModel, EvidenceModel, PlanModel, RunEventModel, TaskModel, ToolCallModel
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
