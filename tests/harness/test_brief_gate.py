"""Frozen Brief Gate v1 acceptance tests against real Runtime/SQLite, offline tools."""

import json
import os
import subprocess
import sys
import tarfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from backend.app.schemas import MessageCreate, RunCreate, SessionCreate
from deepresearch_agent.agents.multi_agent.core.plan_spec import TaskNode
from deepresearch_agent.agents.multi_agent.planner.clarifier import ClarificationResult
from deepresearch_agent.agents.multi_agent.planner.result import PlannerResult
from deepresearch_agent.harness.brief_gate import ExecutionAdmission, classify_brief_gate_execution_state
from deepresearch_agent.harness.contracts import RunStatus, SourceMode, WorkflowMode
from deepresearch_agent.harness.coreact_controller import CoreActController
from deepresearch_agent.harness.drivers_plan_execute import PlanExecuteReportDriver
from deepresearch_agent.harness.errors import AppError, ErrorCode, RunLeaseLost
from deepresearch_agent.harness.research_brief import UnknownSchemaVersion
from deepresearch_agent.persistence import Database
from deepresearch_agent.persistence.models import CheckpointModel, PlanModel, RunModel, TaskModel, ToolCallModel
from deepresearch_agent.persistence.repositories import (
    ArtifactRepository, CheckpointRepository, EventRepository, EvidenceRepository,
    MessageRepository, RunRepository, SessionRepository,
)
from fake_driver import CompletedFakeDriver
from test_coreact_e2e import FakeOrchestrator, ScriptedLLM, action_by_id, make_runtime, ready


class ProbeOrchestrator(FakeOrchestrator):
    def __init__(self, counts):
        super().__init__(ScriptedLLM([action_by_id("plan_1", "检索增强 基础概念"), ready()]))
        self.counts = counts
        self.mutate = None

    def plan(self, state, *, assumptions=None):
        self.counts["plan"] += 1
        result = super().plan(state, assumptions=assumptions)
        if self.mutate is not None:
            return self.mutate(state, result) or result
        return result

    def execute_action(self, state, task, *, progress_callback=None):
        self.counts["tool"] += 1
        return super().execute_action(state, task, progress_callback=progress_callback)


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    db = Database(f"sqlite+aiosqlite:///{tmp_path / 'gate.db'}")
    await db.create_schema()
    session = await SessionRepository(db).create(SessionCreate(title="Brief Gate"))
    _, run, _ = await RunRepository(db).create_for_user_message(
        MessageCreate(session_id=session.session_id, role="user", content="调研检索增强技术"),
        RunCreate(
            session_id=session.session_id, trigger_message_id="atomic",
            source_mode=SourceMode.WEB, workflow_mode=WorkflowMode.PLAN_EXECUTE_REPORT,
            config_snapshot={"sources": ["web"], "web_apis": {"tavily": True, "scholar": True},
                             "brief_gate_required": False, "brief_gate_policy_version": 0},
        ),
    )
    counts = Counter()
    orchestrator = ProbeOrchestrator(counts)
    original_decide = CoreActController.decide

    def decide(self, context):
        counts["controller"] += 1
        # Scripted controller should echo the live candidate ID, not the planner's draft ID.
        if self.llm is orchestrator.controller_model and self.llm.answers:
            answer = self.llm.answers[0]
            task = answer.get("task") if isinstance(answer, dict) else None
            if task and task.get("task_id") == "plan_1":
                for candidate in context.eligible_tasks:
                    if candidate.get("parameters", {}).get("query") == task["query"]:
                        task["task_id"] = candidate["task_id"]
                        break
        return original_decide(self, context)

    monkeypatch.setattr(CoreActController, "decide", decide)

    class Driver(PlanExecuteReportDriver):
        async def execute(self):
            counts["execute"] += 1
            await super().execute()

        async def _execute_coreact_loop(self):
            counts["loop"] += 1
            await super()._execute_coreact_loop()

    last = SimpleNamespace(driver=None)

    def runtime(driver_class=Driver):
        def factory(ctx, events):
            last.driver = driver_class(ctx, orchestrator, events=events)
            return last.driver

        return make_runtime(db, tmp_path, factory)

    yield SimpleNamespace(db=db, id=run.run_id, counts=counts, orchestrator=orchestrator,
                          runtime=runtime, last=last, runs=RunRepository(db), Driver=Driver)
    await db.close()


async def rows(rig, model):
    async with rig.db.sessions() as session:
        return list((await session.scalars(select(model).where(model.run_id == rig.id))).all())


async def update_run(rig, **fields):
    async with rig.db.transaction() as session:
        await session.execute(update(RunModel).where(RunModel.run_id == rig.id).values(**fields))


def dispatch_counts(rig):
    return tuple(rig.counts[k] for k in ("execute", "controller", "tool"))


async def assert_failed(rig, context, code=ErrorCode.CONFIGURATION_INVALID):
    assert context.status is RunStatus.FAILED
    assert (await rig.runs.get(rig.id)).error_code == code.value


async def assert_no_plan_or_report(rig):
    assert not await rows(rig, PlanModel)
    assert await ArtifactRepository(rig.db).get_report(rig.id) is None
    assert all(not json.loads(cp.state_json)["workflow_state"].get("brief_gate")
               for cp in await rows(rig, CheckpointModel))


async def test_bg01_gate_pass_precedes_plan_events_and_survives_each_checkpoint(rig):
    runtime = rig.runtime()
    assert (await runtime.execute_run(rig.id)).status is RunStatus.COMPLETED
    assert rig.counts["plan"] == rig.counts["execute"] == 1
    assert rig.counts["controller"] >= 1 and rig.counts["tool"] >= 1
    checkpoints = sorted(await rows(rig, CheckpointModel), key=lambda cp: cp.version)
    planned = False
    execute_checkpoints = 0
    for cp in checkpoints:
        assert CheckpointRepository.verify(cp)
        context = rig.last.driver.context.model_validate_json(cp.state_json)
        planned |= cp.stage == "planning"
        if planned:
            restored = PlanExecuteReportDriver(context, rig.orchestrator)
            assert classify_brief_gate_execution_state(context, restored) is ExecutionAdmission.PASS
            assert restored.brief_gate["plan_generation"] == context.plan_version == 1
        if cp.stage == "executing":
            execute_checkpoints += 1
    assert planned and execute_checkpoints >= 3
    events = await EventRepository(rig.db).list_after(rig.id)
    kinds = [event.event_type for event in events]
    assert kinds.index("brief_gate.evaluated") < kinds.index("plan.created")
    gate_event = next(event for event in events if event.event_type == "brief_gate.evaluated")
    assert json.loads(gate_event.payload_json)["decision"] == "pass"


@pytest.mark.parametrize("case,code", [
    ("foreign_source", ErrorCode.SOURCE_POLICY_VIOLATION),
    ("foreign_tool", ErrorCode.SOURCE_POLICY_VIOLATION),
    ("disabled_api", ErrorCode.SOURCE_POLICY_VIOLATION),
    ("cycle", ErrorCode.CONFIGURATION_INVALID),
    ("dangling", ErrorCode.CONFIGURATION_INVALID),
    ("zero_budget", ErrorCode.CONFIGURATION_INVALID),
    ("side_effect", ErrorCode.CONFIGURATION_INVALID),
])
async def test_bg02_bg07_invalid_plan_fails_before_persistence_or_execution(rig, case, code):
    def mutate(state, result):
        node = result.plan_spec.task_graph.nodes[0]
        if case == "foreign_source":
            node.source_mode, node.task_type = "graphrag", "local_search"
        elif case == "foreign_tool":
            node.task_type = "local_search"
        elif case == "disabled_api":
            rig.last.driver.context.config_snapshot["web_apis"] = {"tavily": False}
        elif case == "cycle":
            node.depends_on = [node.task_id]
        elif case == "dangling":
            node.depends_on = ["missing"]
        elif case == "zero_budget":
            rig.last.driver.context.budget_limits.max_tool_calls = 0
        else:
            node.parameters["read_only"] = False
            node.parameters["provider_idempotency_key"] = f"call-{state.run_id}-{node.task_id}-a{node.attempt}"

    rig.orchestrator.mutate = mutate
    context = await rig.runtime().execute_run(rig.id)
    await assert_failed(rig, context, code)
    assert context.plan_version == rig.counts["plan"] == 1
    assert dispatch_counts(rig) == (0, 0, 0)
    await assert_no_plan_or_report(rig)


async def test_rel03_partial_web_configuration_allows_missing_key(rig):
    def mutate(state, result):
        rig.last.driver.context.config_snapshot["web_apis"] = {"scholar": False}

    rig.orchestrator.mutate = mutate
    context = await rig.runtime().execute_run(rig.id)
    assert context.status is RunStatus.COMPLETED
    assert rig.counts["tool"] == 1


@pytest.mark.parametrize("entry", ["controller", "parallel", "advisor", "correction", "replay"])
async def test_rel03_rejects_effectful_actions_at_each_dispatch_entry(rig, entry, monkeypatch):
    from deepresearch_agent.harness.action_models import PreActionVerification
    from deepresearch_agent.harness.coreact_controller import ControllerDecision
    from deepresearch_agent.harness.pre_action_advisor import PreActionAdvisor

    monkeypatch.setattr("deepresearch_agent.harness.coreact_loop.COREACT_MAX_PARALLEL", 2 if entry == "parallel" else 1)
    original = rig.orchestrator.execute_action

    def execute(state, task):
        successful, error, record = original(state, task)
        if entry == "correction":
            record.evidence = []
        return successful, error, record

    rig.orchestrator.execute_action = execute

    def effectful(task):
        task.parameters.update(read_only=False, provider_idempotency_key=f"call-{rig.id}-{task.task_id}-a1")
        return task

    if entry == "replay":
        class Crash(rig.Driver):
            async def _coreact_persist_intent(self, plan):
                await super()._coreact_persist_intent(plan)
                raise RunLeaseLost("stop after intent")

        runtime = rig.runtime(Crash)
        await runtime.execute_run(rig.id)
        checkpoint = await runtime.checkpoints.restore(rig.id)
        loop = checkpoint.workflow_state["coreact"]
        for item in [*loop["pending_batch"], loop["pending_action"]]:
            item["task"] = effectful(TaskNode.model_validate(item["task"])).model_dump(mode="json")
        await runtime.checkpoints.save(checkpoint, "executing")
        await update_run(rig, status="interrupted", current_stage="interrupted")
    else:
        if entry == "advisor":
            monkeypatch.setattr("deepresearch_agent.harness.coreact_loop.COREACT_PRE_ACTION_MODE", "advisory")
            monkeypatch.setattr(PreActionAdvisor, "advise", lambda *a, **k: PreActionVerification(status="fail"))

        def decide(self, context):
            if not context.eligible_tasks or context.decisions_used > 1:
                return ControllerDecision(ready_to_report=True)
            task = TaskNode.model_validate(context.eligible_tasks[0])
            if entry == "parallel" and context.decisions_used == 0:
                effectful(rig.last.driver.state.plan.task_graph.nodes[1])
            if entry == "controller" or (entry in {"advisor", "correction"} and context.decisions_used == 1):
                task.parameters["query"] = "侧写副作用测试"
                effectful(task)
            return ControllerDecision(action=task)

        monkeypatch.setattr(CoreActController, "decide", decide)
    await rig.runtime().execute_run(rig.id)
    assert all(task.parameters.get("read_only") is not False for task in rig.orchestrator.executed)
    assert rig.counts["tool"] == int(entry in {"parallel", "correction"})


@pytest.mark.parametrize("case,code", [
    ("invalid_type", ErrorCode.CONFIGURATION_INVALID),
    ("damaged_brief", ErrorCode.CONFIGURATION_INVALID),
    ("higher_brief_version", ErrorCode.UNKNOWN_SCHEMA_VERSION),
    ("wrong_brief_source", ErrorCode.SOURCE_POLICY_VIOLATION),
])
async def test_bg09_schema_and_policy_fail_closed(rig, case, code):
    def mutate(state, result):
        if case == "invalid_type":
            TaskNode(task_type="not-a-task", description="x")
        elif case == "damaged_brief":
            state.context_snapshot["research_brief"]["questions"] = []
        elif case == "higher_brief_version":
            state.context_snapshot["research_brief"]["schema_version"] = 999
        else:
            state.context_snapshot["research_brief"]["allowed_sources"] = ["graphrag"]

    rig.orchestrator.mutate = mutate
    runtime = rig.runtime()
    fail_run = runtime._fail_run

    async def check_error(context, exc):
        if case == "higher_brief_version":
            assert isinstance(exc.__cause__, UnknownSchemaVersion)
        await fail_run(context, exc)

    runtime._fail_run = check_error
    await assert_failed(rig, await runtime.execute_run(rig.id), code)
    assert rig.counts["plan"] == 1 and dispatch_counts(rig) == (0, 0, 0)
    await assert_no_plan_or_report(rig)


def missing_goal(state, result):
    state.context_snapshot["research_brief"]["goal"] = " "


def ask_from_planner(questions):
    def ask(state, result):
        return PlannerResult(clarification=ClarificationResult(needs_clarification=True, questions=questions))
    return ask


async def answer(rig, request, answer_id="a1", content="检索增强的定义与局限"):
    return await rig.runs.record_clarification_answer(
        rig.id, message_id=f"msg_{answer_id}", client_message_id=answer_id,
        content=content, clarification_id=answer_id, question_id=request["question_id"],
    )


@pytest.mark.parametrize("entry", ["context", "planner"])
async def test_bg03a_bg07_two_rounds_restart_and_discard_candidates(rig, entry):
    from test_clarifications import _builder

    runtime = rig.runtime()
    if entry == "context":
        original_get = runtime.messages.get
        async def unresolved_query(message_id):
            row = await original_get(message_id)
            row.content = "继续"
            return row
        runtime.messages.get = unresolved_query
        runtime.context_builder = _builder(rig.db)
    else:
        rig.orchestrator.mutate = ask_from_planner(["请问研究时段？"])
    for round_num in (1, 2):
        context = await runtime.execute_run(rig.id)
        assert context.status is RunStatus.NEEDS_USER_INPUT
        config = json.loads((await rig.runs.get(rig.id)).config_snapshot_json)
        cp = await CheckpointRepository(rig.db).latest(rig.id)
        assert cp.stage == "needs_user_input" and CheckpointRepository.verify(cp)
        assert context.checkpoint_version == cp.version
        payload = json.loads(cp.state_json)
        assert payload["config_snapshot"] == config
        assert config["clarification_state"]["asked_rounds"] == round_num
        assert config["clarification_state"]["pending_fingerprint"]
        assert payload["workflow_state"].get("planner_result") is None
        assert payload["workflow_state"].get("brief_gate") is None
        assert payload["workflow_state"].get("state", {}).get("plan") is None
        assert "research_brief" not in payload["context_snapshot"]
        assert "research_brief" not in payload["workflow_state"].get("state", {}).get("context_snapshot", {})
        await assert_no_plan_or_report(rig)
        assert dispatch_counts(rig) == (0, 0, 0)
        assert (await answer(rig, config["clarification_request"], f"a{round_num}"))[0] == "recorded"
        runtime = rig.runtime()
        reloaded = await runtime._load_context(rig.id)
        assert reloaded.status is RunStatus.QUEUED
        clarification = reloaded.config_snapshot["clarification_state"]
        assert clarification["pending_fingerprint"] is None
        assert len(clarification["answered_qa_fingerprints"]) == round_num
        rig.orchestrator.mutate = missing_goal if round_num == 1 else None
    assert (await runtime.execute_run(rig.id)).status is RunStatus.COMPLETED
    assert rig.counts["execute"] == 1 and rig.counts["tool"] >= 1 and rig.counts["controller"] >= 1


@pytest.mark.parametrize("fault", ["checkpoint", "lease_owner", "lease_expired"])
async def test_bg03b_atomic_wait_rolls_back_without_event(rig, monkeypatch, fault):
    rig.orchestrator.mutate = missing_goal
    runtime = rig.runtime()
    save = CheckpointRepository.save_in_transaction
    if fault == "checkpoint":
        async def fail_after_flush(*args):
            result = await save(*args)
            if args[2] == "needs_user_input":
                raise RuntimeError("crash after inserting checkpoint inside transaction")
            return result
        monkeypatch.setattr(CheckpointRepository, "save_in_transaction", staticmethod(fail_after_flush))
        expected = RuntimeError
    else:
        commit = runtime.runs.commit_clarification_wait
        async def lose(*args, **kwargs):
            if fault == "lease_owner":
                await update_run(rig, lease_owner="takeover")
            else:
                await update_run(rig, lease_expires_at="2000-01-01T00:00:00Z")
            return await commit(*args, **kwargs)
        monkeypatch.setattr(runtime.runs, "commit_clarification_wait", lose)
        expected = RunLeaseLost
    with pytest.raises(expected):
        await runtime.execute_run(rig.id)
    row = await rig.runs.get(rig.id)
    assert row.status == "planning"
    assert "clarification_request" not in json.loads(row.config_snapshot_json)
    assert "clarification_state" not in json.loads(row.config_snapshot_json)
    assert not any(cp.stage == "needs_user_input" for cp in await rows(rig, CheckpointModel))
    assert not any(e.event_type == "run.needs_user_input" for e in await EventRepository(rig.db).list_after(rig.id))
    assert dispatch_counts(rig) == (0, 0, 0)
    await assert_no_plan_or_report(rig)


@pytest.mark.parametrize("third_round", [False, True])
async def test_bg03c_pending_and_answer_replays_or_reasking(rig, third_round):
    from deepresearch_agent.harness.clarifications import build_request

    rig.orchestrator.mutate = ask_from_planner(["范围?", "时间?"])
    runtime = rig.runtime()
    waiting = await runtime.execute_run(rig.id)
    config = waiting.config_snapshot
    request = config["clarification_request"]
    duplicate = build_request({}, questions=["  时间？", "。范围？"], source="brief", now="t2")
    assert await rig.runs.acquire_lease(rig.id, "same", ttl_seconds=30)
    _, updated = await rig.runs.commit_clarification_wait(
        rig.id, "same", duplicate, waiting.model_dump(mode="json"), message="test",
    )
    assert await rig.runs.release_lease(rig.id, "same")
    assert updated["clarification_request"] == request
    assert updated["clarification_state"] == config["clarification_state"]
    assert await answer(rig, request) == ("recorded", "msg_a1")
    assert await answer(rig, request) == ("duplicate", "msg_a1")
    with pytest.raises(AppError) as err:
        await answer(rig, request, content="different answer")
    assert err.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    messages = await MessageRepository(rig.db).list_for_session(waiting.session_id)
    assert len([message for message in messages if message.role == "user"]) == 2
    if third_round:
        rig.orchestrator.mutate = missing_goal
        second = await rig.runtime().execute_run(rig.id)
        assert second.config_snapshot["clarification_state"]["asked_rounds"] == 2
        assert (await answer(rig, second.config_snapshot["clarification_request"], "a2"))[0] == "recorded"
        rig.orchestrator.mutate = ask_from_planner(["目标读者?"])
    else:
        rig.orchestrator.mutate = ask_from_planner(["时间？"])
    await assert_failed(rig, await rig.runtime().execute_run(rig.id))
    assert dispatch_counts(rig) == (0, 0, 0)
    await assert_no_plan_or_report(rig)


@pytest.mark.parametrize("field", ["plan", "source", "budget", "clarification", "generation", "brief"])
async def test_bg04a_runtime_rejects_tampering_before_dispatch(rig, field):
    runtime = rig.runtime()
    transition = runtime._transition

    async def tamper(context, target, **kwargs):
        if target is RunStatus.EXECUTING:
            driver = rig.last.driver
            if field == "plan":
                driver.planner_result.plan_spec.task_graph.nodes[0].parameters["query"] = "tampered"
            elif field == "source":
                context.config_snapshot["sources"] = ["web", "graphrag"]
            elif field == "budget":
                context.budget_limits.max_tool_calls += 1
            elif field == "clarification":
                context.config_snapshot["clarifications"] = [{"clarification_id": "c", "content": "different"}]
            elif field == "generation":
                context.plan_version += 1
            else:
                driver.state.context_snapshot["research_brief"]["goal"] = "different"
        await transition(context, target, **kwargs)

    runtime._transition = tamper
    await assert_failed(rig, await runtime.execute_run(rig.id))
    assert rig.counts["plan"] == 1 and dispatch_counts(rig) == (0, 0, 0)


async def test_bg04a_retry_dispatch_guard_has_zero_new_calls(rig):
    class Retry(rig.Driver):
        async def _execute_coreact_loop(self):
            raise AppError(ErrorCode.RETRIEVAL_TIMEOUT, "injected transient", retryable=True)

    runtime = rig.runtime(Retry)
    transition = runtime._transition
    before = None

    async def tamper(context, target, **kwargs):
        nonlocal before
        if target is RunStatus.RETRYING:
            before = dispatch_counts(rig)
            rig.last.driver.brief_gate["plan_hash"] = "invalid"
        await transition(context, target, **kwargs)

    runtime._transition = tamper
    await assert_failed(rig, await runtime.execute_run(rig.id))
    assert before == dispatch_counts(rig) == (1, 0, 0)


async def test_bg04a_direct_driver_cannot_enter_core_loop(rig):
    runtime = rig.runtime()
    context = await runtime._load_context(rig.id)
    driver = runtime.workflow_factory(context, runtime.events)
    await driver.plan()
    with pytest.raises(AppError) as err:
        await driver.execute()
    assert err.value.code is ErrorCode.CONFIGURATION_INVALID
    assert dispatch_counts(rig) == (1, 0, 0) and rig.counts["loop"] == 0


@pytest.mark.parametrize("window", ["before_plan_checkpoint", "before_transition", "before_dispatch"])
async def test_bg05ab_planning_crash_windows_recover_with_correct_deltas(rig, window):
    runtime = rig.runtime()
    if window == "before_plan_checkpoint":
        def crash(_state, _result):
            raise RunLeaseLost("injected: planning crashed before commit")
        rig.orchestrator.mutate = crash
    else:
        transition = runtime._transition
        async def crash(context, target, **kwargs):
            if target is RunStatus.EXECUTING:
                if window == "before_dispatch":
                    await transition(context, target, **kwargs)
                raise RunLeaseLost("injected: crash before dispatch")
            await transition(context, target, **kwargs)
        runtime._transition = crash
    await runtime.execute_run(rig.id)
    assert rig.counts["plan"] == 1 and dispatch_counts(rig) == (0, 0, 0)
    assert len(await rows(rig, PlanModel)) == (0 if window == "before_plan_checkpoint" else 1)
    checkpoint = await CheckpointRepository(rig.db).latest(rig.id)
    assert checkpoint.stage == ("context_building" if window == "before_plan_checkpoint" else "planning")
    rig.orchestrator.mutate = None
    assert (await rig.runtime().execute_run(rig.id)).status is RunStatus.COMPLETED
    assert rig.counts["plan"] - 1 == (1 if window == "before_plan_checkpoint" else 0)
    assert rig.counts["execute"] == 1 and rig.counts["controller"] >= 1 and rig.counts["tool"] >= 1


@pytest.mark.parametrize("window", ["intent", "before_commit", "after_commit"])
async def test_bg05c_action_crashes_replay_only_uncommitted_actions(rig, window, monkeypatch):
    monkeypatch.setattr("deepresearch_agent.harness.coreact_loop.COREACT_MAX_PARALLEL", 1)

    class Crash(rig.Driver):
        async def _coreact_persist_intent(self, plan):
            await super()._coreact_persist_intent(plan)
            if window == "intent":
                raise RunLeaseLost("crash after intent")

    runtime = rig.runtime(Crash)
    commit = runtime._commit_coreact_step

    async def crash(*args, **kwargs):
        if window == "before_commit":
            raise RunLeaseLost("provider returned, commit not started")
        await commit(*args, **kwargs)
        if window == "after_commit":
            raise RunLeaseLost("crash after action commit")

    runtime._commit_coreact_step = crash
    assert (await runtime.execute_run(rig.id)).status is RunStatus.EXECUTING
    assert rig.counts["plan"] == 1 and rig.counts["execute"] == 1
    assert rig.counts["tool"] == (0 if window == "intent" else 1)
    assert rig.counts["controller"] == 1
    await update_run(rig, status="interrupted")
    final = await rig.runtime().execute_run(rig.id)
    assert final.status is RunStatus.COMPLETED
    assert rig.counts["plan"] - 1 == 0 and rig.counts["execute"] - 1 == 1
    assert rig.counts["tool"] == (2 if window == "before_commit" else 1)
    assert len(await rows(rig, ToolCallModel)) == 1
    assert len(await EvidenceRepository(rig.db).list_for_run(rig.id)) == 1
    assert final.budget_usage.tool_calls == 1


async def stage_checkpoint(rig, *, current_status="executing", legacy=False, cp_mutation=None):
    runtime = rig.runtime()
    transition = runtime._transition

    async def stop(context, target, **kwargs):
        if target is RunStatus.EXECUTING:
            raise RunLeaseLost("stop after planning checkpoint")
        await transition(context, target, **kwargs)

    runtime._transition = stop
    await runtime.execute_run(rig.id)
    context = await runtime.checkpoints.restore(rig.id)
    if legacy:
        config = json.loads((await rig.runs.get(rig.id)).config_snapshot_json)
        for key in ("brief_gate_required", "brief_gate_policy_version"):
            config.pop(key)
        await update_run(rig, config_snapshot_json=json.dumps(config))
        context.workflow_state.pop("brief_gate")
    context.status = RunStatus(current_status)
    if cp_mutation:
        cp_mutation(context)
    await runtime.checkpoints.save(context, current_status)
    await update_run(rig, status=current_status)
    return context


async def test_bg04b_bg08_checkpoint_cannot_downgrade_new_run_or_forge_legacy(rig):
    def forge(context):
        context.config_snapshot.update({"brief_gate_required": False, "brief_gate_policy_version": 0})
        context.workflow_state["brief_gate"] = None
        context.workflow_state["coreact"].update(phase="act", step_index=2)
        context.workflow_state["state"]["execution_records"] = [{"task_id": "fake", "session_id": context.session_id, "worker_type": "fake"}]

    await stage_checkpoint(rig, cp_mutation=forge)
    runtime = rig.runtime()
    reloaded = await runtime._load_context(rig.id)
    assert reloaded.config_snapshot["brief_gate_required"] is True
    assert reloaded.config_snapshot["brief_gate_policy_version"] == 1
    before = dispatch_counts(rig)
    await assert_failed(rig, await runtime.execute_run(rig.id))
    assert dispatch_counts(rig) == before == (0, 0, 0)


@pytest.mark.parametrize("scenario", ["staged", "old_fresh", "old_midflight", "old_replan", "fake"])
async def test_bg06a_legacy_only_midflight_and_test_driver_opt_out(rig, scenario):
    if scenario == "fake":
        runtime = rig.runtime(lambda context, _, events: CompletedFakeDriver(context, events))
        final = await runtime.execute_run(rig.id)
        assert final.status is RunStatus.COMPLETED, (await rig.runs.get(rig.id)).error_message
        return

    def configure(context):
        if scenario == "staged":
            context.workflow_state["orchestration"] = "staged_v1"
        if scenario in {"old_midflight", "old_replan"}:
            context.workflow_state["coreact"].update(phase="act", step_index=2)

    status = "replanning" if scenario == "old_replan" else "executing"
    await stage_checkpoint(rig, current_status=status, legacy=True, cp_mutation=configure)
    if scenario in {"staged", "old_fresh", "old_midflight", "old_replan"}:
        context = await rig.runtime().execute_run(rig.id)
        await assert_failed(rig, context, ErrorCode.LEGACY_WORKFLOW_UNSUPPORTED if scenario == "staged" else ErrorCode.CONFIGURATION_INVALID)
        assert dispatch_counts(rig) == (0, 0, 0)
        return


@pytest.mark.parametrize("marker", ["requested", "admitted", "old_pending", "old_admitted", "dual", "wrong_generation"])
async def test_rel01_interrupted_replan_uses_only_attributed_generation(rig, marker):
    def mutate(context):
        context.budget_usage.replans = 1
        if marker in {"requested", "old_pending", "dual"}:
            context.workflow_state["verification_failures"] = ["min_evidence"]
        if marker == "requested":
            context.workflow_state["replan_state"] = {"state": "requested", "trigger_plan_version": context.plan_version, "failures": ["min_evidence"]}
        if marker in {"admitted", "wrong_generation"}:
            context.workflow_state["replan_state"] = {"state": "admitted", "plan_generation": context.plan_version + (marker == "wrong_generation")}
        if marker in {"old_pending", "dual"}:
            context.workflow_state["replan_pending"] = True
        if marker in {"old_admitted", "dual"}:
            context.workflow_state["replan_admitted"] = True

    await stage_checkpoint(rig, current_status="replanning", cp_mutation=mutate)
    await update_run(rig, status="interrupted", current_stage="interrupted")
    final = await rig.runtime().execute_run(rig.id)
    if marker in {"dual", "wrong_generation"}:
        assert final.status is RunStatus.FAILED and dispatch_counts(rig) == (0, 0, 0)
        assert rig.counts["plan"] == 1
    else:
        assert final.status is RunStatus.COMPLETED
        assert final.budget_usage.replans == 1
        assert rig.counts["plan"] == 1 + (marker in {"requested", "old_pending"})
        assert final.workflow_state.get("replan_state") is None


@pytest.mark.parametrize("window", ["before_request", "after_request", "after_admission"])
async def test_rel01_replan_commit_windows_keep_debit_and_skip_obsolete_plan(rig, window, monkeypatch):
    monkeypatch.setattr("deepresearch_agent.harness.coreact_loop.COREACT_MAX_PARALLEL", 1)
    original = rig.orchestrator.execute_action

    def execute(state, task):
        succeeded, error, record = original(state, task)
        if rig.counts["plan"] == 1:
            record.evidence = []
        return succeeded, error, record

    rig.orchestrator.execute_action = execute

    def new_plan_ids(state, result):
        if rig.counts["plan"] >= 2:
            for node in result.plan_spec.task_graph.nodes:
                node.task_id = f"new_{node.task_id}"
                node.parameters["query"] += " 补充资料"

    rig.orchestrator.mutate = new_plan_ids
    runtime = rig.runtime()
    commit = runtime._commit_plan_boundary

    async def crash(context, target, **kwargs):
        event = kwargs["event_type"]
        if window == "before_request" and event == "plan.replanning":
            raise RunLeaseLost("before requested transaction")
        await commit(context, target, **kwargs)
        if (window, event) in {("after_request", "plan.replanning"), ("after_admission", "plan.revised")}:
            raise RunLeaseLost("after transaction commit")

    runtime._commit_plan_boundary = crash
    await runtime.execute_run(rig.id)
    row = await rig.runs.get(rig.id)
    assert json.loads(row.usage_json)["usage"]["replans"] == int(window != "before_request")
    plans_before = rig.counts["plan"]
    tool_calls_before = len(rig.orchestrator.executed)
    await update_run(rig, status="interrupted", current_stage="interrupted")
    resumed = rig.runtime()
    persist_intent = resumed._make_intent_persist

    def inspect_intent(*args, **kwargs):
        persist = persist_intent(*args, **kwargs)

        async def inspect(driver):
            await persist(driver)
            checkpoint = await resumed.checkpoints.restore(rig.id)
            assert checkpoint.plan_version == 2
            assert not checkpoint.workflow_state.get("replan_state")
            assert checkpoint.workflow_state["coreact"]["pending_action"]["plan_generation"] == 2

        return inspect

    resumed._make_intent_persist = inspect_intent
    final = await resumed.execute_run(rig.id)
    assert final.status is RunStatus.COMPLETED, (await rig.runs.get(rig.id)).error_message
    assert final.budget_usage.replans == 1
    assert rig.counts["plan"] - plans_before == int(window != "after_admission")
    resumed_actions = rig.orchestrator.executed[tool_calls_before:]
    plans = {plan.plan_id: plan.version for plan in await rows(rig, PlanModel)}
    task_generations = {task.task_id: plans[task.plan_id] for task in await rows(rig, TaskModel)}
    assert resumed_actions and all(task_generations[task.task_id] == 2 for task in resumed_actions)
    assert all(task.parameters["query"].endswith(" 补充资料") for task in resumed_actions)
    events = await EventRepository(rig.db).list_after(rig.id)
    assert sum(event.event_type == "plan.replanning" for event in events) == 1
    assert sum(event.event_type == "plan.revised" for event in events) == 1
    assert not final.workflow_state.get("replan_state")


async def test_rel01_rollback_reader_isolated_from_incompatible_nonterminal_runs(rig, tmp_path):
    import io

    base = await rig.runs.get(rig.id)
    cases = {
        "requested": ("replanning", {"replan_state": {"state": "requested", "trigger_plan_version": 1, "failures": ["min_evidence"]}}),
        "admitted": ("interrupted", {"replan_state": {"state": "admitted", "plan_generation": 2}}),
        "multi_attempt": ("executing", {"coreact": {"committed_action_attempts": ["action_task#a1", "action_task#a2"]}}),
        "paused": ("paused", {}),
        "waiting": ("needs_user_input", {}),
    }
    checkpoint = CheckpointRepository(rig.db)
    ids = {}
    for label, (status, workflow) in cases.items():
        _, row, _ = await rig.runs.create_for_user_message(
            MessageCreate(session_id=base.session_id, role="user", content=label),
            RunCreate(session_id=base.session_id, trigger_message_id="atomic",
                      source_mode=SourceMode.WEB, workflow_mode=WorkflowMode.PLAN_EXECUTE_REPORT),
        )
        ids[label] = row.run_id
        await rig.runs.update_status(row.run_id, status=status, current_stage=status)
        await checkpoint.save(row.run_id, status, {"status": status, "workflow_state": workflow})

    # Intake and workers are absent in the fixture. The old reader gets an empty,
    # separately provisioned database while every incompatible run stays isolated.
    async with rig.db.sessions() as session:
        inventory = {row.run_id: row.status for row in await session.scalars(select(RunModel).where(
            RunModel.status.in_(RunRepository.NONTERMINAL_STATUSES),
        ))}
    assert {label: inventory[run_id] for label, run_id in ids.items()} == {label: status for label, (status, _) in cases.items()}
    for run_id in ids.values():
        assert CheckpointRepository.verify(await checkpoint.latest(run_id))

    old_root = tmp_path / "rollback-reader"
    old_root.mkdir()
    root = Path(__file__).resolve().parents[2]
    archive = subprocess.check_output(["git", "archive", "5a6878b", "src", "backend"], cwd=root)
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(old_root, filter="data")
    script = """
import asyncio
import sys
from deepresearch_agent.harness.recovery import RecoveryManager
from deepresearch_agent.persistence import Database
from deepresearch_agent.persistence.repositories import RunRepository

async def check():
    db = Database('sqlite+aiosqlite:///:memory:')
    try:
        await db.create_schema()
        runs = RunRepository(db)
        assert await RecoveryManager(runs).scan() == []
        for run_id in sys.argv[1:]:
            assert await runs.get(run_id) is None
            assert not await runs.resume(run_id)
            assert not await runs.acquire_lease(run_id, 'rollback-worker')
    finally:
        await db.close()

asyncio.run(check())
"""
    result = subprocess.run([sys.executable, "-B", "-c", script, *ids.values()], cwd=old_root,
                            env={**os.environ, "PYTHONPATH": str(old_root / "src")}, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("damage", [None, "generation", "null_gate"])
async def test_rel06_legacy_requires_attributable_durable_record(rig, damage, monkeypatch):
    monkeypatch.setattr("deepresearch_agent.harness.coreact_loop.COREACT_MAX_PARALLEL", 1)
    runtime = rig.runtime()
    commit = runtime._commit_coreact_step

    async def crash(*args, **kwargs):
        await commit(*args, **kwargs)
        raise RunLeaseLost("after a real settlement")

    runtime._commit_coreact_step = crash
    await runtime.execute_run(rig.id)
    context = await runtime.checkpoints.restore(rig.id)
    context.workflow_state.pop("brief_gate")
    if damage == "null_gate":
        context.workflow_state["brief_gate"] = None
    if damage == "generation":
        context.plan_version += 1
    await runtime.checkpoints.save(context, "executing")
    row = await rig.runs.get(rig.id)
    config = json.loads(row.config_snapshot_json)
    config.pop("brief_gate_policy_version")
    config.pop("brief_gate_required")
    await update_run(rig, status="interrupted", current_stage="interrupted", config_snapshot_json=json.dumps(config))
    before = dispatch_counts(rig)
    final = await rig.runtime().execute_run(rig.id)
    if damage is None:
        assert final.status is RunStatus.COMPLETED
        assert rig.counts["plan"] == 1 and rig.counts["tool"] == before[2]
    else:
        await assert_failed(rig, final)
        assert dispatch_counts(rig) == before


@pytest.mark.parametrize("field", ["pending_batch", "pending_action"])
async def test_bg06b_unsettled_replan_intent_fails_before_planning(rig, field):
    def add_pending(context):
        context.budget_usage.replans = 1
        context.workflow_state["replan_state"] = {"state": "requested", "trigger_plan_version": context.plan_version, "failures": ["min_evidence"]}
        plan = context.workflow_state["planner_result"]["plan_spec"]
        item = {"task": plan["task_graph"]["nodes"][0], "rubric": {"rubric_id": "intent"}}
        context.workflow_state["coreact"].update(phase="act", **{field: [item] if field == "pending_batch" else item})

    await stage_checkpoint(rig, current_status="replanning", cp_mutation=add_pending)
    before = rig.counts.copy()
    await assert_failed(rig, await rig.runtime().execute_run(rig.id))
    assert rig.counts == before
    assert [plan.version for plan in await rows(rig, PlanModel)] == [1]


@pytest.mark.parametrize("with_record", [False, True])
async def test_rel02_no_record_and_zero_evidence_settle_without_fabricating_rows(rig, with_record, monkeypatch):
    monkeypatch.setattr("deepresearch_agent.harness.coreact_loop.COREACT_MAX_PARALLEL", 1)
    original = rig.orchestrator.execute_action

    def execute(state, task):
        if not with_record:
            rig.counts["tool"] += 1
            return False, "no record", None
        _, _, record = original(state, task)
        record.evidence = []
        return True, None, record

    rig.orchestrator.execute_action = execute
    runtime = rig.runtime()
    commit = runtime._commit_coreact_step

    async def crash_after_settlement(*args, **kwargs):
        await commit(*args, **kwargs)
        raise RunLeaseLost("crash after action settlement")

    runtime._commit_coreact_step = crash_after_settlement
    await runtime.execute_run(rig.id)
    restored = await runtime.checkpoints.restore(rig.id)
    loop = restored.workflow_state["coreact"]
    assert len(loop["committed_action_attempts"]) == 1
    settlement = next(iter(loop["attempt_settlements"].values()))
    assert settlement["l1"] == ("present" if with_record else "not_applicable")
    assert settlement["l2"] == "not_applicable" and settlement["verdict"]["passed"] is False
    assert len(await rows(rig, ToolCallModel)) == restored.budget_usage.tool_calls == int(with_record)
    assert len(restored.workflow_state["state"]["execution_records"]) == int(with_record)
    assert not await EvidenceRepository(rig.db).list_for_run(rig.id)


async def test_rel02_l1_only_recovers_without_second_provider_call(rig, monkeypatch):
    from deepresearch_agent.persistence.repositories import PlanTaskToolRepository
    from deepresearch_agent.harness.coreact_verifier import CoreActVerifier

    monkeypatch.setattr("deepresearch_agent.harness.coreact_loop.COREACT_MAX_PARALLEL", 1)
    runtime = rig.runtime()

    async def crash_after_tool_call(context, driver, budget, **kwargs):
        record = driver.execution_records()[0]
        call = record.tool_calls[0]
        repo = PlanTaskToolRepository(rig.db)
        await repo.prepare_tool_call(tool_call_id=call.tool_call_id, run_id=rig.id, task_id=record.task_id,
                                    tool_name=call.tool_name, source_mode=call.source_mode, args=call.args)
        await repo.complete_tool_call(call.tool_call_id, result={
            "retrieval_results": [item.model_dump(mode="json") for item in record.evidence],
        })
        raise RunLeaseLost("legacy process stopped after L1")

    runtime._commit_coreact_step = crash_after_tool_call
    await runtime.execute_run(rig.id)
    before = await runtime.checkpoints.restore(rig.id)
    assert before.workflow_state["coreact"]["pending_action"]
    assert not before.workflow_state["coreact"]["committed_action_attempts"]
    recovered_task_id = before.workflow_state["coreact"]["pending_action"]["task"]["task_id"]
    await update_run(rig, status="interrupted", current_stage="interrupted")
    monkeypatch.setattr("deepresearch_agent.harness.coreact_loop.COREACT_SEMANTIC_ENABLED", True)
    verifier_calls = []
    recovery_order = []
    original_verify = CoreActVerifier.verify

    def observe_recovery_policy(self, **kwargs):
        if kwargs["task"].task_id == recovered_task_id:
            verifier_calls.append((kwargs["semantic_allowed"], kwargs["semantic_fn"]))
        return original_verify(self, **kwargs)

    monkeypatch.setattr(CoreActVerifier, "verify", observe_recovery_policy)
    resumed_runtime = rig.runtime()
    original_recover = resumed_runtime._recover_partial_attempts
    original_persist_plan = resumed_runtime._persist_plan
    original_persist_execution = resumed_runtime._persist_execution

    async def observe_recovery(*args, **kwargs):
        recovery_order.append("l1_preflight")
        return await original_recover(*args, **kwargs)

    async def observe_plan_persist(context, driver, *, session=None):
        if session is None:
            recovery_order.append("snapshot_plan_write")
        return await original_persist_plan(context, driver, session=session)

    async def observe_execution_persist(*args, **kwargs):
        recovery_order.append("snapshot_execution_write")
        return await original_persist_execution(*args, **kwargs)

    resumed_runtime._recover_partial_attempts = observe_recovery
    resumed_runtime._persist_plan = observe_plan_persist
    resumed_runtime._persist_execution = observe_execution_persist
    final = await resumed_runtime.execute_run(rig.id)
    assert final.status is RunStatus.COMPLETED
    assert recovery_order and recovery_order[0] == "l1_preflight"
    assert "snapshot_plan_write" not in recovery_order
    assert recovery_order.index("l1_preflight") < recovery_order.index("snapshot_execution_write")
    assert verifier_calls and verifier_calls[0] == (False, None)
    assert rig.counts["tool"] == 1
    assert len(await rows(rig, ToolCallModel)) == final.budget_usage.tool_calls == 1
    assert len(await EvidenceRepository(rig.db).list_for_run(rig.id)) == 1
    assert len(final.workflow_state["coreact"]["committed_action_attempts"]) == 1


@pytest.mark.parametrize("higher_schema", [False, True])
async def test_bg07_bg09_replanning_preserves_committed_plan_and_adds_no_dispatch(rig, higher_schema):
    config = json.loads((await rig.runs.get(rig.id)).config_snapshot_json)
    await update_run(rig, config_snapshot_json=json.dumps({**config, "min_evidence": 10}))
    before = None

    def reject(state, result):
        nonlocal before
        if rig.counts["plan"] != 2:
            return
        before = dispatch_counts(rig)
        if higher_schema:
            state.context_snapshot["research_brief"]["schema_version"] = 999
        else:
            result.plan_spec.task_graph.nodes[0].depends_on = ["missing"]

    rig.orchestrator.mutate = reject
    final = await rig.runtime().execute_run(rig.id)
    await assert_failed(rig, final, ErrorCode.UNKNOWN_SCHEMA_VERSION if higher_schema else ErrorCode.CONFIGURATION_INVALID)
    assert rig.counts["plan"] == 2 and rig.counts["tool"] >= 1
    assert dispatch_counts(rig) == before
    assert [plan.version for plan in await rows(rig, PlanModel)] == [1]
    assert final.workflow_state["brief_gate"]["plan_generation"] == 1
    assert await ArtifactRepository(rig.db).get_report(rig.id) is None


async def test_r29_rejects_overlength_task_id_before_persistence(rig):
    from deepresearch_agent.persistence.repositories import PlanTaskToolRepository

    with pytest.raises(AppError, match="长度"):
        await PlanTaskToolRepository(rig.db).save_plan(
            run_id=rig.id, plan_id="plan-r29", version=1, status="ready",
            plan={}, tasks=[{"task_id": "t" * 65, "task_type": "web_search"}],
            source_mode="web",
        )


async def test_r29_rejects_primary_key_ownership_collisions(rig):
    from deepresearch_agent.persistence.models import TaskModel
    from deepresearch_agent.persistence.repositories import PlanTaskToolRepository
    from deepresearch_agent.persistence.repositories.utils import utc_now_iso

    now = utc_now_iso()
    async with rig.db.transaction() as session:
        session.add(PlanModel(plan_id="shared-plan", run_id=rig.id, version=1, status="ready", plan_json="{}", created_at=now, updated_at=now))
        session.add(TaskModel(task_id="shared-task", run_id=rig.id, plan_id="shared-plan", task_type="web_search", source_mode="web", status="pending", task_json="{}", created_at=now, updated_at=now))
        session.add(ToolCallModel(tool_call_id="shared-call", run_id=rig.id, task_id="shared-task", tool_name="tavily", source_mode="web", status="prepared", args_json="{}", created_at=now))

    with pytest.raises(AppError, match="归属"):
        async with rig.db.transaction() as session:
            await PlanTaskToolRepository.save_plan_in_transaction(
                session, run_id="other-run", plan_id="shared-plan", version=1,
                status="ready", plan={}, tasks=[], source_mode="web",
            )
    with pytest.raises(AppError, match="归属"):
        async with rig.db.transaction() as session:
            await PlanTaskToolRepository.save_plan_in_transaction(
                session, run_id=rig.id, plan_id="new-plan", version=2,
                status="ready", plan={}, tasks=[{"task_id": "shared-task", "task_type": "web_search"}], source_mode="web",
            )
    with pytest.raises(AppError, match="归属"):
        await PlanTaskToolRepository(rig.db).prepare_tool_call(
            tool_call_id="shared-call", run_id=rig.id, task_id="different-task",
            tool_name="tavily", source_mode="web", args={},
        )


async def test_r29_rejects_overlength_tool_call_id(rig):
    from deepresearch_agent.persistence.repositories import PlanTaskToolRepository

    with pytest.raises(AppError, match="长度"):
        await PlanTaskToolRepository(rig.db).prepare_tool_call(
            tool_call_id="c" * 65, run_id=rig.id, task_id=None,
            tool_name="tavily", source_mode="web", args={},
        )


def test_r29_generation_ids_are_stable_and_rewrite_dependencies():
    from deepresearch_agent.agents.multi_agent.executor.base_executor import compact_task_id, wire_plan_generation_ids

    first = {"task_id": "old-a", "depends_on": []}
    second = {"task_id": "old-b", "depends_on": ["old-a"]}
    planner = SimpleNamespace(task_graph=SimpleNamespace(nodes=[SimpleNamespace(**first), SimpleNamespace(**second)]))
    execution = SimpleNamespace(task_graph=SimpleNamespace(nodes=[SimpleNamespace(**first), SimpleNamespace(**second)]))
    wire_plan_generation_ids([planner, execution], "run-r29", 2)
    expected = [compact_task_id("run-r29", 2, 0), compact_task_id("run-r29", 2, 1)]
    assert [node.task_id for node in planner.task_graph.nodes] == expected
    assert [node.task_id for node in execution.task_graph.nodes] == expected
    assert planner.task_graph.nodes[1].depends_on == [expected[0]]
    replay = SimpleNamespace(task_graph=SimpleNamespace(nodes=[SimpleNamespace(**first), SimpleNamespace(**second)]))
    wire_plan_generation_ids([replay], "run-r29", 2)
    assert [node.task_id for node in replay.task_graph.nodes] == expected
    assert compact_task_id("run-r29", 3, 0) not in expected


def test_r29_compact_task_and_tool_call_ids_fit_persisted_bound():
    from deepresearch_agent.agents.multi_agent.executor.base_executor import compact_task_id

    run_id = "run_" + "a" * 32
    task_id = compact_task_id(run_id, 99, 0)
    assert task_id == "tg99_" + task_id[5:]
    assert len(task_id) <= 13
    for attempt in (1, 999):
        tool_call_id = f"call-{run_id}-{task_id}-a{attempt}"
        assert len(tool_call_id) <= 64


async def test_r29_existing_plan_version_and_task_owner_are_fail_closed(rig):
    from deepresearch_agent.persistence.repositories import PlanTaskToolRepository
    from deepresearch_agent.persistence.repositories.utils import utc_now_iso

    now = utc_now_iso()
    async with rig.db.transaction() as session:
        session.add(PlanModel(plan_id="versioned", run_id=rig.id, version=2, status="ready", plan_json="{}", created_at=now, updated_at=now))
    with pytest.raises(AppError, match="版本"):
        await PlanTaskToolRepository(rig.db).save_plan(
            run_id=rig.id, plan_id="versioned", version=3, status="ready", plan={}, tasks=[], source_mode="web",
        )
    async with rig.db.sessions() as session:
        row = await session.get(PlanModel, "versioned")
        assert row.version == 2
    async with rig.db.transaction() as session:
        session.add(PlanModel(plan_id="owner-plan", run_id=rig.id, version=1, status="ready", plan_json="{}", created_at=now, updated_at=now))
        session.add(TaskModel(task_id="owned-by-other", run_id=rig.id, plan_id="owner-plan", task_type="web_search", source_mode="web", status="pending", task_json="{}", created_at=now, updated_at=now))
    with pytest.raises(AppError, match="归属"):
        await PlanTaskToolRepository(rig.db).save_plan(
            run_id=rig.id, plan_id="new-plan", version=3, status="ready", plan={},
            tasks=[{"task_id": "owned-by-other", "task_type": "web_search"}], source_mode="web",
        )
