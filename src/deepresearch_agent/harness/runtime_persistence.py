"""Runtime persistence for stage boundaries, action settlement, and artifacts."""
from __future__ import annotations


import json
import hashlib
from contextvars import ContextVar
from typing import Any
from backend.app.schemas import RunEventCreate
from sqlalchemy import select
from deepresearch_agent.harness.action_models import canonical_sha256
from deepresearch_agent.harness.budgets import BudgetManager
from deepresearch_agent.harness.versioning import EVENT_SCHEMA_VERSION
from deepresearch_agent.harness.run_context import RunContext
from deepresearch_agent.context.artifact_edit import ArtifactEditContextBuilder
from deepresearch_agent.persistence.models import ArtifactModel, EvidenceModel, PlanModel, RunEventModel, TaskModel, ToolCallModel
from deepresearch_agent.persistence.repositories import CheckpointRepository, EventRepository, EvidenceRepository
from deepresearch_agent.persistence.repositories.utils import json_text, utc_now_iso


execution_owner = ContextVar("runtime_execution_owner", default=None)

_DISPATCH_INTENT = "coreact.dispatch_intent"
_TOOL_TERMINAL = "coreact.tool_terminal"


def _intent_payload(checkpoint, generation, members):
    """Bind a fenced intent event to its checkpoint and ordered tool requests."""
    from deepresearch_agent.agents.multi_agent.core.plan_spec import TaskNode
    from deepresearch_agent.agents.multi_agent.executor.base_executor import BaseExecutor

    return {
        "run_id": checkpoint.run_id,
        "plan_generation": generation,
        "batch_id": members[0].batch_id,
        "checkpoint_id": checkpoint.checkpoint_id,
        "checkpoint_version": checkpoint.version,
        "checkpoint_hash": checkpoint.state_hash,
        "members": [{
            "task_id": item.task["task_id"],
            "attempt_key": item.attempt_key,
            "attempt": item.attempt,
            "position": item.batch_pos,
            "tool_call_id": f"call-{checkpoint.run_id}-{item.task['task_id']}-a{item.attempt}",
            "request_hash": canonical_sha256(BaseExecutor.build_default_inputs(None, TaskNode.model_validate(item.task))),
            "frozen_hash": canonical_sha256(item.model_dump(mode="json")),
        } for item in sorted(members, key=lambda member: (member.attempt, member.batch_pos))],
    }


def _terminal_payload(row, intent_event_id):
    """Bind the first terminal write to the intent without using wall-clock time."""
    return {
        "tool_call_id": row.tool_call_id,
        "intent_event_id": intent_event_id,
        "l1_hash": canonical_sha256({name: getattr(row, name) for name in (
            "run_id", "task_id", "tool_call_id", "tool_name", "source_mode", "args_json",
            "status", "result_json", "error_code",
        )}),
    }


class RuntimePersistMixin:
    async def _commit_clarification_wait(self, context: RunContext, driver: Any, *, owner: str, message: str) -> None:
        from deepresearch_agent.harness.clarifications import ClarificationRejected, request_from_config
        from deepresearch_agent.harness.contracts import RunStatus

        request = request_from_config(context.config_snapshot)
        context.context_snapshot.pop("research_brief", None)
        if driver is not None and getattr(driver, "requires_brief_gate", False) is True:
            driver.planner_result = driver.state.plan = driver.brief_gate = None
            driver.state.context_snapshot.pop("research_brief", None)
            context.workflow_state = driver.snapshot()
        else:
            # ContextBuilder runs before any driver exists. Its rebuild must
            # not reuse a candidate (or credential) from a previous checkpoint.
            context.workflow_state = {}
        if context.status not in {RunStatus.CONTEXT_BUILDING, RunStatus.PLANNING} or request is None:
            raise ClarificationRejected("当前阶段不能请求澄清或缺少有效问题")
        self.state_machine.validate(context.status, RunStatus.NEEDS_USER_INPUT)
        self._attach_prefix_usage(context)
        version, config = await self.runs.commit_clarification_wait(
            context.run_id, owner, request, context.model_dump(mode="json"), message=message,
            broadcast=self.events.broadcast_committed,
        )
        context.checkpoint_version = version
        context.config_snapshot = config
        context.status = RunStatus.NEEDS_USER_INPUT

    async def _persist_plan(self, context: RunContext, driver: Any, *, session=None) -> None:
        if self.trajectory is None:
            return
        record = driver.plan_record()
        if record is None:
            return
        plan, tasks = record
        plan_id = str(plan.get("plan_id") or f"plan_{context.run_id}_{context.plan_version}")
        kwargs = dict(run_id=context.run_id, plan_id=plan_id, version=context.plan_version,
                      status=str(plan.get("status", "executing")), plan=plan, tasks=tasks, source_mode=context.source_mode.value)
        if session is not None:
            await self.trajectory.save_plan_in_transaction(session, **kwargs)
        elif (owner := execution_owner.get()) is not None:
            async with self.runs.database.transaction() as transaction:
                await self.runs.fence(transaction, context.run_id, owner, context.status.value)
                await self.trajectory.save_plan_in_transaction(transaction, **kwargs)
        else:
            await self.trajectory.save_plan(**kwargs)

    async def _save_checkpoint(self, context, stage, *, contract_checks=()):
        owner = execution_owner.get()
        if owner is None:
            return await self.checkpoints.save(context, stage)
        async with self.runs.database.transaction() as session:
            await self.runs.fence(session, context.run_id, owner, context.status.value)
            for check in contract_checks:
                await self.contract_repository.upsert_in_transaction(session, check)
            checkpoint = await CheckpointRepository.save_in_transaction(session, context.run_id, stage, context.model_dump(mode="json"))
        context.checkpoint_version = checkpoint.version
        return checkpoint

    async def _commit_plan_boundary(self, context, target, *, event_type, payload, driver=None):
        source = context.status
        if source is not target:
            self.state_machine.validate(source, target)
        owner = execution_owner.get()
        self._attach_prefix_usage(context)
        stage = target.value
        state = {**context.model_dump(mode="json"), "status": stage}
        async with self.runs.database.transaction() as session:
            run = await self.runs.fence(session, context.run_id, owner, source.value)
            if driver is not None:
                await self._persist_plan(context, driver, session=session)
            run.current_stage = stage
            if run.status != "pausing":
                run.status = stage
            run.usage_json = json_text({"limits": context.budget_limits.model_dump(), "usage": context.budget_usage.model_dump()})
            run.error_code = run.error_message = None
            run.updated_at = utc_now_iso()
            checkpoint = await CheckpointRepository.save_in_transaction(session, context.run_id, stage, state)
            events = []
            if driver is not None and getattr(driver, "brief_gate", None):
                events.append(await EventRepository.append_in_transaction(session, RunEventCreate(
                    run_id=context.run_id, event_type="brief_gate.evaluated", stage=stage,
                    payload={"decision": "pass", "plan_generation": context.plan_version, "gate_version": driver.brief_gate["gate_version"]},
                )))
            events.append(await EventRepository.append_in_transaction(session, RunEventCreate(
                run_id=context.run_id, event_type=event_type, stage=stage, payload=payload,
            )))
        context.status = target
        context.checkpoint_version = checkpoint.version
        for event in events:
            await self.events.broadcast_committed(event)

    async def _commit_coreact_step(self, context: RunContext, driver: Any, budget: BudgetManager, *, owner: str = "", step_event=None) -> None:
        """Persist one controller action durably, then snapshot the loop state.

        Idempotency: plan/task rows use stable IDs and tool calls/evidence use
        stable IDs, so re-running this after a crash re-writes the same rows
        instead of duplicating them. The checkpoint keeps the loop cursor so a
        takeover resumes at the next action instead of replaying the batch.
        """
        events = []
        artifact_proof_claims: list[tuple[str, str, str, str, str]] = []
        artifact_id_changes: list[tuple[dict[str, Any], str]] = []
        evidence_state_changes = []
        prior_usage = budget.usage.model_dump()
        try:
            async with self.runs.database.transaction() as session:
                run = (await self.runs.fence(session, context.run_id, owner, context.status.value)
                       if owner else None)
                await self._persist_plan(context, driver, session=session)
                await session.flush()
                await self._persist_execution_in_transaction(
                    session, context, driver, budget, events,
                    artifact_proof_claims=artifact_proof_claims, artifact_id_changes=artifact_id_changes,
                    evidence_state_changes=evidence_state_changes,
                    record_terminal_proof=run is not None and context.status.value == "executing",
                )
                workflow_state = driver.snapshot()
                if run is not None:
                    run.usage_json = json_text(budget.snapshot())
                checkpoint_state = context.model_dump(mode="json")
                checkpoint_state.update(workflow_state=workflow_state, budget_usage=budget.usage.model_dump(mode="json"))
                checkpoint = await CheckpointRepository.save_in_transaction(
                    session, context.run_id, "executing", checkpoint_state,
                )
                if step_event is not None:
                    events.append(await EventRepository.append_in_transaction(session, RunEventCreate(
                        run_id=context.run_id, event_type="coreact.step_committed", stage="executing", payload=step_event,
                    )))
        except BaseException:
            self._rollback_execution_memory(
                budget, prior_usage, artifact_id_changes, evidence_state_changes, artifact_proof_claims,
            )
            raise
        driver._action_commit_durable = True
        context.budget_usage = budget.usage
        context.workflow_state = workflow_state
        context.checkpoint_version = checkpoint.version
        for event in events:
            await self.events.broadcast_committed(event)

    @staticmethod
    def _artifact_references(result: Any) -> dict[str, tuple[str, str, str]]:
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        if not isinstance(result, dict):
            return {}
        references = {}
        for entry in result.get("retrieval_results", []) or []:
            if not isinstance(entry, dict):
                continue
            metadata = entry.get("metadata") or {}
            extra = metadata.get("extra") or {} if isinstance(metadata, dict) else {}
            if not isinstance(extra, dict):
                continue
            if not any(key in extra for key in ("artifact_path", "artifact_sha256", "content_proof_version", "artifact_id")):
                continue
            path = extra.get("artifact_path")
            digest = extra.get("artifact_sha256")
            artifact_id = extra.get("artifact_id")
            version = extra.get("content_proof_version")
            if not all(isinstance(value, str) and value for value in (path, digest, artifact_id, version)):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily Artifact 证明字段不完整")
            prior = references.get(path)
            reference = (digest, artifact_id, version)
            if prior is not None and prior != reference:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "单次工具结果的 Artifact 路径存在冲突")
            references[path] = reference
        return references

    def _rollback_execution_memory(
        self, budget, prior_usage, artifact_id_changes, evidence_state_changes, artifact_proof_claims,
    ):
        from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

        for result, result_id, content_hash, extra in reversed(evidence_state_changes):
            result.result_id = result_id
            result.metadata.content_hash = content_hash
            result.metadata.extra.clear()
            result.metadata.extra.update(extra)
        for extra, previous_id in reversed(artifact_id_changes):
            extra["artifact_id"] = previous_id
        for field, value in prior_usage.items():
            setattr(budget.usage, field, value)
        for proof_run, proof_call, proof_path, proof_digest, proof_id in artifact_proof_claims:
            TavilyProvider.restore_artifact_proof(
                artifact_store=self.artifact_store, run_id=proof_run, tool_call_id=proof_call,
                relative_path=proof_path, sha256=proof_digest, artifact_id=proof_id,
            )

    async def _register_call_artifacts(
        self, session, run_id: str, driver, record, call, existing, *, allow_registration: bool,
        artifact_proof_claims: list[tuple[str, str, str, str, str]],
        artifact_id_changes: list[tuple[dict[str, Any], str]],
    ) -> None:
        references = self._artifact_references(call.result)
        from deepresearch_agent.harness.errors import AppError, ErrorCode
        from deepresearch_agent.persistence.artifact_store import StoredArtifact
        from deepresearch_agent.persistence.repositories.trajectory import ArtifactRepository

        result = call.result if isinstance(call.result, dict) else {}
        result_entries = result.get("retrieval_results", [])
        terminal = existing is not None and existing.status in {"completed", "failed"}
        previous_references = {}
        if terminal:
            try:
                previous = json.loads(existing.result_json) if existing.result_json else None
            except (TypeError, ValueError) as exc:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "既有终态工具结果无法核验") from exc
            previous_references = self._artifact_references(previous)
            if set(previous_references) != set(references) or any(
                previous_references[path][0] != reference[0]
                or previous_references[path][2] != reference[2]
                for path, reference in references.items()
            ):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "终态工具调用的 Artifact 结果不可重绑")

        provider_is_tavily = result.get("provider") in {"tavily", "tavily_search"}
        if not references:
            if provider_is_tavily and any(
                not isinstance(entry, dict)
                or not isinstance(entry.get("evidence"), str)
                or len(entry["evidence"]) >= 12000
                or bool(((entry.get("metadata") or {}).get("extra") or {}).get("content_truncated"))
                for entry in result_entries or []
            ):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "截断的 Tavily 证据缺少原始 Artifact 证明")
            return
        if (call.tool_name != "web_search" or call.source_mode != "web" or not provider_is_tavily
                or not isinstance(result.get("retrieval_results"), list) or not result_entries
                or len(references) != 1):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily Artifact 调用来源或结果形状无效")
        if self.artifact_store is None:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 文件存储未配置")
        if self.artifact_repository is None:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 注册依赖未配置")

        expected_prefix = f"{run_id}/tavily/{call.tool_call_id}/"
        path, (digest, proposed_id, version) = next(iter(references.items()))
        expected_path = f"{expected_prefix}{digest[:16]}.json"
        if version != "tavily_v1" or path != expected_path:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily Artifact 来源或路径不匹配")
        content = self.artifact_store.read_strict(path, digest)
        self._verify_tavily_raw_evidence(result, result_entries, content)
        if record.evidence:
            self._verify_tavily_raw_evidence(result, [item.to_dict() for item in record.evidence], content)
        expected_id = "art_" + hashlib.sha256(f"{path}:{digest}".encode("utf-8")).hexdigest()[:32]
        if terminal:
            model = (await session.execute(
                select(ArtifactModel).where(ArtifactModel.relative_path == path)
            )).scalar_one_or_none()
            prior_id = previous_references[path][1]
            if (model is None or model.run_id != run_id or model.sha256 != digest
                    or model.size_bytes != len(content) or model.artifact_id != prior_id
                    or proposed_id not in {expected_id, model.artifact_id}):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "终态 L1 引用的 Artifact 未登记或不一致")
        else:
            from deepresearch_agent.retrieval.tavily_provider import TavilyProvider

            registered_model = (await session.execute(
                select(ArtifactModel).where(ArtifactModel.relative_path == path)
            )).scalar_one_or_none()
            if registered_model is not None and (
                registered_model.run_id != run_id
                or registered_model.sha256 != digest
                or registered_model.size_bytes != len(content)
                or proposed_id not in {expected_id, registered_model.artifact_id}
            ):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 路径已登记但内容或身份不一致")
            claimed = (
                allow_registration
                and TavilyProvider.consume_current_artifact_proof(
                    artifact_store=self.artifact_store, run_id=run_id, tool_call_id=call.tool_call_id,
                    relative_path=path, sha256=digest, artifact_id=expected_id,
                )
            )
            if not claimed:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "首次 Artifact 注册缺少当前 Tavily Provider 凭据")
            artifact_proof_claims.append((run_id, call.tool_call_id, path, digest, expected_id))
            artifact = StoredArtifact(expected_id, path, "application/json", len(content), digest, version)
            model = await ArtifactRepository.record_immutable_in_transaction(session, artifact, run_id=run_id)
        def canonicalize(extra):
            if (isinstance(extra, dict) and extra.get("artifact_path") == path
                    and extra.get("artifact_sha256") == digest and extra.get("content_proof_version") == version
                    and extra.get("artifact_id") == proposed_id and proposed_id != model.artifact_id):
                artifact_id_changes.append((extra, proposed_id))
                extra["artifact_id"] = model.artifact_id

        def canonicalize_result(entry):
            if isinstance(entry, dict):
                metadata = entry.get("metadata")
                canonicalize(metadata.get("extra") if isinstance(metadata, dict) else None)
            else:
                canonicalize(entry.metadata.extra)

        for entry in result_entries:
            metadata = entry.get("metadata")
            extra = metadata.get("extra") if isinstance(metadata, dict) else None
            if not isinstance(extra, dict) or extra.get("artifact_path") != path:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 结果缺少统一 Artifact 引用")
            canonicalize(extra)
        for evidence in record.evidence:
            if evidence.metadata.extra.get("artifact_path") != path:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 账本证据缺少统一 Artifact 引用")
            canonicalize_result(evidence)

        state = getattr(driver, "state", None)
        execution_context = getattr(state, "execution_context", None)
        if execution_context is None or proposed_id == model.artifact_id:
            return
        for entry in execution_context.retrieval_cache.get(record.task_id, []):
            canonicalize_result(entry)
        intermediate = execution_context.intermediate_results.get(record.task_id, {})
        for entry in (intermediate.get("raw_result") or {}).get("retrieval_results", []):
            canonicalize_result(entry)
        tracker = execution_context.evidence_registry.get("tracker", {})
        for registry in (tracker.get("state"), getattr(tracker.get("_instance"), "registry", None)):
            if isinstance(registry, dict):
                for key in ("by_id", "by_key"):
                    for entry in registry.get(key, {}).values():
                        if (result := entry.get("result")) is not None:
                            canonicalize_result(result)

    @staticmethod
    def _verify_tavily_raw_evidence(result: dict[str, Any], entries: list[dict[str, Any]], raw_content: bytes) -> None:
        from deepresearch_agent.harness.errors import AppError, ErrorCode
        from deepresearch_agent.retrieval.web_utils import content_hash, normalize_content, normalize_url

        if result.get("provider") not in {"tavily", "tavily_search"}:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Artifact 证明来源不受信任")
        try:
            raw = json.loads(raw_content)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 原始 Artifact 不是有效 JSON") from exc
        raw_results = raw.get("results") if isinstance(raw, dict) else None
        if not isinstance(raw_results, list):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 原始 Artifact 缺少 results 列表")

        bodies: dict[tuple[str, str], set[str]] = {}
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            try:
                source = normalize_url(str(item.get("url") or ""))
            except ValueError:
                continue
            full = normalize_content(str(item.get("raw_content") or item.get("content") or ""))
            bodies.setdefault((source, content_hash(full)), set()).add(full)

        for entry in entries:
            if not isinstance(entry, dict) or entry.get("source") != "tavily_search" or entry.get("source_mode") != "web":
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 证据来源形状不匹配")
            metadata = entry.get("metadata")
            if not isinstance(metadata, dict):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 证据缺少元数据")
            extra = metadata.get("extra")
            if not isinstance(extra, dict) or extra.get("content_proof_version") != "tavily_v1":
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 证据缺少受控摘要版本")
            try:
                source_id = normalize_url(str(metadata.get("source_id") or ""))
                source_url = normalize_url(str(metadata.get("url") or ""))
            except ValueError as exc:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 证据来源 URL 无效") from exc
            digest = metadata.get("content_hash")
            if source_id != source_url or not isinstance(digest, str):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 证据来源摘要不匹配")
            candidates = bodies.get((source_id, digest), set())
            if len(candidates) != 1:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 原始 Artifact 无法唯一匹配证据来源与正文")
            full = next(iter(candidates))
            if extra.get("content_truncated") is not (len(full) > 12000):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 证据截断标记与原文不一致")
            if not isinstance(entry.get("evidence"), str) or entry["evidence"] != full[:12000]:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "Tavily 证据正文与原始 Artifact 前缀不一致")

    async def _persist_execution_in_transaction(
        self, session, context, driver, budget, events, *, allow_artifact_registration: bool = True,
        artifact_proof_claims: list[tuple[str, str, str, str, str]] | None = None,
        artifact_id_changes: list[tuple[dict[str, Any], str]] | None = None,
        evidence_state_changes: list | None = None,
        record_terminal_proof: bool = False,
    ):
        from deepresearch_agent.harness.errors import AppError, ErrorCode
        from deepresearch_agent.harness.policies import SourcePolicy

        if artifact_proof_claims is None:
            artifact_proof_claims = []
        if artifact_id_changes is None:
            artifact_id_changes = []
        if evidence_state_changes is None:
            evidence_state_changes = []
        run_id = context.run_id
        rows = await session.scalars(select(RunEventModel).where(
            RunEventModel.run_id == run_id, RunEventModel.event_type.in_(("task.completed", "task.failed", "tool.completed", "tool.failed")),
        ))
        published_tasks = set()
        published_calls = set()
        for row in rows:
            if row.event_type in {"task.completed", "task.failed"}:
                published_tasks.add(json.loads(row.payload_json or "{}").get("task_id"))
            elif row.event_type in {"tool.completed", "tool.failed"}:
                published_calls.add(json.loads(row.payload_json or "{}").get("tool_call_id"))

        async def append(event_type, payload):
            events.append(await EventRepository.append_in_transaction(session, RunEventCreate(
                run_id=run_id, event_type=event_type, stage="executing", payload=payload,
            )))

        records = driver.execution_records()
        intent_by_call = {}
        if record_terminal_proof and records:
            intents = await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == run_id, RunEventModel.event_type == _DISPATCH_INTENT,
            ))
            for intent in intents:
                payload = json.loads(intent.payload_json)
                if payload.get("plan_generation") == context.plan_version:
                    for member in payload["members"]:
                        intent_by_call.setdefault(member["tool_call_id"], []).append((intent.event_id, member))
        durable = list(await session.scalars(select(ToolCallModel).where(ToolCallModel.run_id == run_id)))
        # An old process could commit a ToolCall before persisting its usage or cursor.
        budget.usage.tool_calls = max(budget.usage.tool_calls, len(durable))
        budget.usage.tavily_calls = max(budget.usage.tavily_calls, sum(
            SourcePolicy.TOOL_API.get(row.tool_name) == "tavily"
            or (row.tool_name not in SourcePolicy.TOOL_API and row.source_mode == "web") for row in durable
        ))
        budget.usage.scholar_api_calls = max(budget.usage.scholar_api_calls, sum(
            SourcePolicy.TOOL_API.get(row.tool_name) == "scholar" for row in durable
        ))
        budget.assert_available()
        reported_tokens = sum(self._token_usage_total(record.metadata.token_usage) for record in records)
        if reported_tokens:
            budget.observe_tokens(reported_tokens)
        for record in records:
            if record.task_id not in published_tasks:
                review = record.metadata.environment.get("coreact", {}).get("verdict", {})
                failed = review.get("passed") is False or any(call.status == "failed" for call in record.tool_calls)
                status = "failed" if failed else "completed"
                await append(f"task.{status}", {"task_id": record.task_id, "record_id": record.record_id,
                                                "status": status, "evidence_count": len(record.evidence)})
                published_tasks.add(record.task_id)
            for call in record.tool_calls:
                existing = await session.get(ToolCallModel, call.tool_call_id)
                if existing and (existing.run_id != run_id or existing.task_id != record.task_id):
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "工具调用归属不明确")
                await self._register_call_artifacts(
                    session, run_id, driver, record, call, existing,
                    allow_registration=allow_artifact_registration,
                    artifact_proof_claims=artifact_proof_claims, artifact_id_changes=artifact_id_changes,
                )
                if existing is None:
                    api = SourcePolicy.TOOL_API.get(call.tool_name)
                    budget.consume_tool(tavily=api == "tavily" or (api is None and call.source_mode == "web"), scholar=api == "scholar")
                    existing = ToolCallModel(tool_call_id=call.tool_call_id, run_id=run_id, task_id=record.task_id,
                                             tool_name=call.tool_name, source_mode=call.source_mode,
                                             args_json=json_text(call.args), status="prepared", created_at=utc_now_iso())
                    session.add(existing)
                if existing.status == "prepared":
                    clean_prepared = all(value is None for value in (
                        existing.result_json, existing.error_code, existing.completed_at,
                    ))
                    existing.status = "failed" if call.status == "failed" else "completed"
                    existing.result_json = json_text(call.result) if call.result is not None else None
                    existing.error_code = "TOOL_FAILED" if call.status == "failed" else None
                    existing.completed_at = utc_now_iso()
                    matches = intent_by_call.get(call.tool_call_id, [])
                    if clean_prepared and len(matches) == 1:
                        intent_id, member = matches[0]
                        request_hash = canonical_sha256(call.args)
                        if (member["task_id"] == existing.task_id
                                and member["request_hash"] == request_hash
                                and canonical_sha256(json.loads(existing.args_json)) == request_hash
                                and existing.tool_name == call.tool_name and existing.source_mode == call.source_mode):
                            await append(_TOOL_TERMINAL, _terminal_payload(existing, intent_id))
                if call.tool_call_id not in published_calls:
                    payload = {
                        "task_id": record.task_id, "tool_call_id": call.tool_call_id, "tool_name": call.tool_name,
                        "status": call.status, "result_count": len(record.evidence),
                    }
                    if isinstance(call.args, dict) and call.args.get("query"):
                        payload["query"] = str(call.args["query"])[:300]
                    if isinstance(call.result, dict):
                        rendered = json.dumps(call.result, ensure_ascii=False, default=str)
                        payload.update(result_count=len(call.result.get("result_ids", []) or []) or len(record.evidence),
                                       output_preview=rendered[:4000], output_truncated=len(rendered) > 4000)
                    await append("tool.failed" if call.status == "failed" else "tool.completed", payload)
                    published_calls.add(call.tool_call_id)
        for task_id, tool_call_id, provider, result in driver.evidence_results():
            evidence_state_changes.append((
                result, result.result_id, result.metadata.content_hash, dict(result.metadata.extra),
            ))
            for assigned, data in self.evidence_ledger.assign(run_id=run_id, task_id=task_id, tool_call_id=tool_call_id,
                                                               provider=str(provider), results=[result]):
                if await session.get(EvidenceModel, data.evidence_id) is None:
                    await EvidenceRepository.upsert_in_transaction(session, data, metadata=assigned.metadata.model_dump(mode="json"))
                    await append("evidence.added", {"task_id": task_id, "evidence_id": data.evidence_id, "source_mode": data.source_mode.value})

    @staticmethod
    def _read_terminal_result(row, *, strict):
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        if strict:
            if (row.status not in {"completed", "failed"} or not (row.completed_at or "").strip()
                    or (row.error_code is not None if row.status == "completed" else row.error_code != "TOOL_FAILED")):
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown L1 terminal status or completion is invalid")
            if row.tool_name != "web_search" or row.source_mode != "web":
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复工具结果来源未知或不受支持")
        try:
            result = json.loads(row.result_json) if row.result_json else None
        except (TypeError, ValueError) as exc:
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "持久化工具结果无效") from exc
        if strict and row.status == "failed":
            if row.result_json is not None:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "failed 工具调用携带成功结果内容")
            return result
        entries = result.get("retrieval_results") if isinstance(result, dict) else None
        if row.status == "completed" and not isinstance(entries, list):
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "旧工具结果缺少可归属的检索记录")
        if strict and (result.get("source_mode") != row.source_mode
                       or result.get("provider") not in ("tavily", "tavily_search")):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复工具结果来源未知或不受支持")
        if strict and set(result) - {"answer", "retrieval_results", "provider", "source_mode"}:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复工具结果包含不受支持的字段")
        if strict and "answer" in result and (
            any(not isinstance(entry, dict) or not isinstance(entry.get("evidence"), str) for entry in entries)
            or result["answer"] != "\n\n".join(entry["evidence"] for entry in entries)
        ):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复工具结果正文与证据不一致")
        return result

    async def _read_recovery_evidence(self, session, row, result, *, strict):
        from deepresearch_agent.agents.multi_agent.core.retrieval_result import RetrievalResult
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        entries = result.get("retrieval_results") if isinstance(result, dict) else None
        try:
            evidence = [RetrievalResult.from_dict(entry) for entry in entries or []]
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Evidence 格式无效") from exc
        if strict:
            for item in evidence:
                digest = item.metadata.content_hash
                if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Evidence 摘要不是规范 SHA-256")
        references = self._artifact_references(result)
        is_tavily = isinstance(result, dict) and result.get("provider") in ("tavily", "tavily_search")
        truncated_without_artifact = any(
            bool((item.metadata.extra or {}).get("content_truncated"))
            for item in evidence
        ) and not references
        if truncated_without_artifact or (is_tavily and evidence and not references):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复的 Tavily 证据缺少已登记原始 Artifact")
        if references:
            if not is_tavily or len(references) != 1:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Artifact 来源或数量不受支持")
            if self.artifact_store is None:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Artifact 文件存储未配置")
            path, (digest, artifact_id, proof_version) = next(iter(references.items()))
            if strict and any(item.metadata.extra.get("artifact_path") != path for item in evidence):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Evidence 缺少各自的原始 Artifact 引用")
            expected_path = f"{row.run_id}/tavily/{row.tool_call_id}/{digest[:16]}.json"
            if proof_version != "tavily_v1" or path != expected_path:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Artifact 来源或路径不匹配")
            artifact_row = (await session.execute(select(ArtifactModel).where(
                ArtifactModel.relative_path == path,
            ))).scalar_one_or_none()
            expected_id = "art_" + hashlib.sha256(f"{path}:{digest}".encode("utf-8")).hexdigest()[:32]
            if (artifact_row is None or artifact_row.run_id != row.run_id
                    or artifact_row.sha256 != digest or artifact_row.artifact_id != artifact_id
                    or (artifact_id != expected_id and not artifact_id.startswith("art_"))):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Artifact 未注册或登记不一致")
            raw_content = self.artifact_store.read_strict(path, digest)
            if len(raw_content) != artifact_row.size_bytes:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Artifact 文件长度与登记不一致")
            self._verify_tavily_raw_evidence(result, entries or [], raw_content)
        return evidence

    async def _recover_partial_attempts(self, context, driver, *, observed_batch=False):
        from deepresearch_agent.agents.multi_agent.core.execution_record import ExecutionRecord, ToolCall
        from deepresearch_agent.harness.brief_gate import validate_action_admission
        from deepresearch_agent.harness.errors import AppError, ErrorCode
        from deepresearch_agent.agents.multi_agent.core.plan_spec import TaskNode

        loop = getattr(driver, "coreact_loop", None)
        if loop is None or self.trajectory is None:
            return
        recovered = {}
        recovered_verifier_policies = {}
        inflight = [item for item in loop.inflight_items() if item.attempt_key not in loop.committed_action_attempts]
        task_ids = {item.task.get("task_id") for item in inflight if isinstance(item.task, dict) and item.task.get("task_id")}
        call_ids = {
            f"call-{context.run_id}-{item.task['task_id']}-a{item.attempt}"
            for item in inflight if isinstance(item.task, dict) and item.task.get("task_id")
        }
        async with self.runs.database.sessions() as session:
            rows = {row.tool_call_id: row for row in await session.scalars(
                select(ToolCallModel).where(
                    (ToolCallModel.tool_call_id.in_(call_ids))
                    | (ToolCallModel.task_id.in_(task_ids))
                ),
            )} if call_ids else {}
            task_rows = {row.task_id: row for row in await session.scalars(
                select(TaskModel).where(TaskModel.task_id.in_(task_ids)),
            )} if task_ids else {}
            plan_ids = {row.plan_id for row in task_rows.values()}
            plans = {row.plan_id: row for row in await session.scalars(
                select(PlanModel).where(PlanModel.plan_id.in_(plan_ids)),
            )} if plan_ids else {}
            for item in inflight:
                task = TaskNode.model_validate(item.task)
                validate_action_admission(context, task)
                call_id = f"call-{context.run_id}-{task.task_id}-a{item.attempt}"
                row = rows.get(call_id)
                # Absence is explicitly inconclusive: it is not proof that dispatch did not occur.
                if row is None:
                    conflicting = any(
                        candidate.task_id == task.task_id
                        and candidate.tool_call_id.endswith(f"-a{item.attempt}")
                        for candidate in rows.values()
                    )
                    if conflicting:
                        raise AppError(ErrorCode.CONFIGURATION_INVALID, "持久化工具调用 attempt 身份冲突")
                    continue
                task_row = task_rows.get(task.task_id)
                plan_row = plans.get(task_row.plan_id) if task_row is not None else None
                if (row.run_id != context.run_id or row.task_id != task.task_id
                        or task_row is None or task_row.run_id != context.run_id
                        or plan_row is None or plan_row.run_id != context.run_id
                        or plan_row.version != item.plan_generation
                        or task_row.plan_id != plan_row.plan_id
                        or row.tool_call_id != call_id or row.tool_name != task.task_type
                        or row.source_mode != task.source_mode):
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "持久化工具调用与在途动作身份不匹配")
                try:
                    args = json.loads(row.args_json)
                except (TypeError, ValueError) as exc:
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "持久化工具调用参数无效") from exc
                from deepresearch_agent.agents.multi_agent.executor.base_executor import BaseExecutor
                expected_args = BaseExecutor.build_default_inputs(None, task)
                if not isinstance(args, dict) or args != expected_args:
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "持久化工具调用参数与在途动作不匹配")
                if row.status == "prepared":
                    if observed_batch and any(value is not None for value in (
                        row.result_json, row.completed_at, row.error_code,
                    )):
                        raise AppError(
                            ErrorCode.ARTIFACT_INTEGRITY_FAILED,
                            "observed_unknown prepared L1 contains terminal outcome fields",
                        )
                    continue
                if row.status not in {"completed", "failed"}:
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "持久化工具调用状态无效")
                from deepresearch_agent.harness.coreact_verifier import VERIFIER_VERSION
                policy = item.verifier_policy
                if (not isinstance(policy, dict)
                        or policy.get("mode") != "deterministic"
                        or policy.get("verifier_version") != VERIFIER_VERSION
                        or policy.get("semantic_allowed") is not False
                        or policy.get("semantic_required") is not False
                        or policy.get("rubric_semantic_check") is not False):
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "L1 恢复缺少可证明等价的原 verifier 策略")
                recovered_verifier_policies[item.attempt_key] = dict(policy)
                result = self._read_terminal_result(row, strict=observed_batch)
                saved = list(await session.scalars(select(EvidenceModel).where(
                    EvidenceModel.run_id == context.run_id, EvidenceModel.tool_call_id == call_id,
                )))
                evidence = await self._read_recovery_evidence(session, row, result, strict=observed_batch)
                assigned = self.evidence_ledger.assign(run_id=context.run_id, task_id=task.task_id, tool_call_id=call_id,
                                                       provider=row.tool_name, results=evidence)
                assigned_by_id = {data.evidence_id: data for _, data in assigned}
                if observed_batch and len(assigned_by_id) != len(assigned):
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown L1 derives duplicate Evidence IDs")
                if any(entry.evidence_id not in assigned_by_id for entry in saved):
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "旧持久证据无法与工具结果对应")
                if any(
                    entry.artifact_id != assigned_by_id[entry.evidence_id].artifact_id
                    or entry.source_id != assigned_by_id[entry.evidence_id].source_id
                    or entry.content_hash != assigned_by_id[entry.evidence_id].content_hash
                    or entry.summary != assigned_by_id[entry.evidence_id].summary
                    for entry in saved
                ):
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复证据内容或 Artifact 引用与工具结果不一致")
                recovered[item.attempt_key] = ExecutionRecord(
                    task_id=task.task_id, session_id=context.session_id, worker_type="retrieval_executor",
                    inputs={"payload": args, "task": item.task}, evidence=evidence,
                    tool_calls=[ToolCall(tool_call_id=call_id, tool_name=row.tool_name, source_mode=row.source_mode,
                                         args=args, result=result,
                                         status="failed" if row.status == "failed" else "success")],
                )
        driver._recovered_attempts = recovered
        driver._recovered_verifier_policies = recovered_verifier_policies

    async def _verify_observed_batch_evidence(
        self, context, recovered, attempt_by_call_id, committed_keys, baseline_ids,
        histories, batch_id, first_intent, terminal_orders,
    ) -> None:
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        candidates_by_id = {}
        for key, record in recovered.items():
            for item in record.evidence:
                candidates_by_id.setdefault(item.result_id, []).append((key, item))

        async with self.runs.database.sessions() as session:
            relevant_calls = set(attempt_by_call_id)
            events = list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == context.run_id,
                RunEventModel.event_type.in_(("tool.completed", "tool.failed", "evidence.added")),
            ).order_by(RunEventModel.event_id)))
            tool_event_order = {}
            tool_event_identity = {}
            evidence_events = {}
            for event in events:
                try:
                    payload = json.loads(event.payload_json)
                except (TypeError, ValueError) as exc:
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown action event is malformed") from exc
                if event.event_type in {"tool.completed", "tool.failed"}:
                    call_id = payload.get("tool_call_id") if isinstance(payload, dict) else None
                    if isinstance(call_id, str):
                        if call_id in tool_event_order:
                            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown tool event is duplicated")
                        tool_event_order[call_id] = event.event_id
                        # The Run column and call key identify the event. If the
                        # payload also carries a Run, it must agree with the column.
                        tool_event_identity[call_id] = (
                            event.event_type, event.stage, payload.get("run_id", event.run_id),
                            payload.get("task_id"), payload.get("tool_name"),
                        )
                    if isinstance(call_id, str) and call_id in relevant_calls:
                        key = attempt_by_call_id[call_id]
                        if key not in recovered:
                            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown uncommitted action has a terminal event")
                        record = recovered[key]
                        call = record.tool_calls[0]
                        expected_type = "tool.failed" if call.status == "failed" else "tool.completed"
                        if tool_event_identity[call_id] != (
                            expected_type, "executing", context.run_id, record.task_id, call.tool_name,
                        ):
                            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown action event identity or status conflicts")
                elif isinstance(payload, dict) and isinstance(payload.get("evidence_id"), str):
                    evidence_events.setdefault(payload["evidence_id"], []).append((event.event_id, event.stage, payload))

            committed_batch = [key for key in attempt_by_call_id.values() if key in committed_keys]
            ordered_events = [
                (tool_event_order.get(call_id), key)
                for call_id, key in attempt_by_call_id.items() if key in committed_keys
            ]
            if (any(order is None for order, _ in ordered_events)
                    or [key for _, key in sorted(ordered_events)] != committed_batch):
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown committed action order lacks independent event proof")

            for evidence_id in sorted(candidates_by_id.keys() | baseline_ids):
                candidates = candidates_by_id.get(evidence_id, [])
                saved = await session.get(EvidenceModel, evidence_id)
                if saved is None:
                    # An uncommitted L1 can supply prospective L2 through its
                    # registered raw artifact. An existing ledger prefix cannot.
                    if evidence_id in baseline_ids or any(key in committed_keys for key, _ in candidates):
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown ledger Evidence is unregistered")
                    continue
                if saved.run_id != context.run_id:
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown Evidence belongs to another run")
                owner_call_id = saved.tool_call_id
                owner_key = attempt_by_call_id.get(owner_call_id)
                if owner_key is not None:
                    owner = next((item for key, item in candidates if key == owner_key), None)
                    owner_terminal = terminal_orders.get(owner_call_id)
                    owner_tool_name = recovered[owner_key].tool_calls[0].tool_name if owner is not None else None
                elif evidence_id in baseline_ids:
                    owner, owner_terminal, owner_tool_name = await self._read_observed_baseline_owner(
                        session, context, saved, committed_keys, histories, batch_id,
                    )
                else:
                    owner, owner_terminal, owner_tool_name = None, None, None
                if owner is None or owner_terminal is None:
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown Evidence has no trusted owner L1 or terminal proof")
                owner_event = tool_event_order.get(owner_call_id)
                committed_consumers = [key for key, _ in candidates if key in committed_keys]
                if owner_key is not None and owner_key not in committed_keys and committed_consumers:
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "committed action depends on an uncommitted Evidence owner")
                writes = evidence_events.get(evidence_id, [])
                if owner_event is not None:
                    if (tool_event_identity[owner_call_id] != (
                            "tool.completed", "executing", context.run_id, saved.task_id, owner_tool_name,
                        ) or owner_event <= owner_terminal):
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown Evidence owner lacks a matching visible completion")
                    if len(writes) != 1 or writes[0][2].get("task_id") != saved.task_id:
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown Evidence first write conflicts with its registered owner")
                    owner_write, write_stage, write_payload = writes[0]
                    if (owner_write <= owner_event
                            or write_stage != "executing"
                            or write_payload.get("source_mode") != saved.source_mode
                            or (owner_key is None and owner_write >= first_intent)
                            or any(
                                (consumer_event := tool_event_order.get(call_id)) is None
                                or consumer_event < owner_write
                                for call_id, key in attempt_by_call_id.items()
                                if key in committed_consumers and key != owner_key
                            )):
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown Evidence owner is not its first visible writer")
                elif writes or owner_key is None or committed_consumers:
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "observed_unknown shared Evidence lacks a visible first writer")
                metadata = owner.metadata.model_dump(mode="json")
                extra = metadata["extra"]
                try:
                    stored_metadata = json.loads(saved.metadata_json)
                except (TypeError, ValueError) as exc:
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "registered Evidence metadata is malformed") from exc
                if (saved.task_id != extra.get("task_id") or saved.tool_call_id != extra.get("tool_call_id")
                        or saved.provider != extra.get("provider") or saved.source_mode != owner.source_mode
                        or saved.source_id != owner.metadata.source_id or saved.title != owner.metadata.title
                        or saved.content_hash != owner.metadata.content_hash or saved.artifact_id != extra.get("artifact_id")
                        or saved.score != owner.score or stored_metadata != metadata
                        or saved.summary != self.evidence_ledger._summary(owner.evidence)):
                    raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "registered Evidence conflicts with its trusted owner L1")
                for _, consumer in candidates:
                    if (consumer.evidence != owner.evidence or consumer.source_mode != owner.source_mode
                            or consumer.metadata.source_id != owner.metadata.source_id
                            or consumer.metadata.content_hash != owner.metadata.content_hash
                            or self.evidence_ledger._summary(consumer.evidence) != saved.summary):
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "shared Evidence conflicts with its consumer L1")

    async def _read_observed_baseline_owner(self, session, context, saved, committed_keys, histories, batch_id):
        from deepresearch_agent.agents.multi_agent.core.plan_spec import TaskNode
        from deepresearch_agent.agents.multi_agent.executor.base_executor import BaseExecutor
        from deepresearch_agent.harness.brief_gate import validate_action_admission
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        if not saved.task_id or not saved.tool_call_id:
            return None, None, None
        row = await session.get(ToolCallModel, saved.tool_call_id)
        task_row = await session.get(TaskModel, saved.task_id)
        if (row is None or row.run_id != context.run_id or row.task_id != saved.task_id
                or task_row is None or task_row.run_id != context.run_id
                or row.tool_name != task_row.task_type or row.source_mode != task_row.source_mode):
            return None, None, None
        plan = await session.get(PlanModel, task_row.plan_id)
        if plan is None or plan.run_id != context.run_id or not 1 <= plan.version <= context.plan_version:
            return None, None, None
        call_prefix = f"call-{context.run_id}-{saved.task_id}-a"
        if not row.tool_call_id.startswith(call_prefix):
            return None, None, None
        attempt = row.tool_call_id[len(call_prefix):]
        owner_key = f"action_{saved.task_id}#a{attempt}"
        if attempt not in {"1", "2"} or owner_key not in committed_keys:
            return None, None, None
        try:
            task = TaskNode.model_validate_json(task_row.task_json)
            args = json.loads(row.args_json)
        except (TypeError, ValueError) as exc:
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown baseline request is malformed") from exc
        if (task.task_id != saved.task_id or task.task_type != row.tool_name or task.source_mode != row.source_mode
                or args != BaseExecutor.build_default_inputs(None, task)):
            return None, None, None
        validate_action_admission(context, task)
        result = self._read_terminal_result(row, strict=True)
        evidence = await self._read_recovery_evidence(session, row, result, strict=True)
        assigned = self.evidence_ledger.assign(
            run_id=context.run_id, task_id=row.task_id, tool_call_id=row.tool_call_id,
            provider=row.tool_name, results=evidence,
        )
        matching = [item for item, data in assigned if data.evidence_id == saved.evidence_id]
        if len(matching) != 1:
            return None, None, None
        owner_batches = [
            (identity, history) for identity, history in histories.items()
            if any(owner_key in members for _, members, _, _, _ in history.values())
        ]
        if len(owner_batches) != 1 or owner_batches[0][0] == batch_id:
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown historical owner has no unique frozen batch")
        owner_batch_id, history = owner_batches[0]
        members = self._dispatch_members(history)
        ordered = sorted(members.values(), key=lambda item: (item.attempt, item.batch_pos or 0))
        call_ids = {f"call-{context.run_id}-{item.task.get('task_id')}-a{item.attempt}" for item in ordered}
        calls = list(await session.scalars(select(ToolCallModel).where(
            ToolCallModel.run_id == context.run_id, ToolCallModel.tool_call_id.in_(call_ids),
        )))
        # Verify the exact L1 used to derive this Evidence.
        rows_by_id = {call.tool_call_id: call for call in calls}
        rows_by_id[row.tool_call_id] = row
        _, terminal_order = await self._verify_dispatch_order(
            context, plan.version, owner_batch_id, history, ordered, rows_by_id.values(), {row.tool_call_id},
        )
        return matching[0], terminal_order[row.tool_call_id], row.tool_name

    @staticmethod
    def _dispatch_histories(checkpoints):
        from deepresearch_agent.harness.coreact_state import PendingAction
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        histories = {}
        for checkpoint in checkpoints:
            try:
                state = json.loads(checkpoint.state_json)
                workflow = state.get("workflow_state") if isinstance(state, dict) else None
                loop = workflow.get("coreact") if isinstance(workflow, dict) else None
                if not isinstance(loop, dict):
                    continue
                pending = loop.get("pending_batch", [])
                if not isinstance(pending, list):
                    raise ValueError("pending_batch must be a list")
                if loop.get("pending_action") is not None:
                    pending = [*pending, loop["pending_action"]]
                by_batch = {}
                for value in pending:
                    item = PendingAction.model_validate(value)
                    if item.batch_id is None:
                        continue
                    members = by_batch.setdefault(item.batch_id, {})
                    if item.attempt_key in members and members[item.attempt_key] != item:
                        raise ValueError("conflicting duplicate pending attempts")
                    members[item.attempt_key] = item
                if not by_batch:
                    continue
                committed = loop.get("committed_action_attempts", [])
                if (not isinstance(committed, list) or any(not isinstance(key, str) for key in committed)
                        or len(committed) != len(set(committed))):
                    raise ValueError("malformed committed attempt cursor")
                for batch_id, members in by_batch.items():
                    histories.setdefault(batch_id, {})[checkpoint.checkpoint_id] = (
                        checkpoint, members, committed, state, loop,
                    )
            except (TypeError, ValueError) as exc:
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown checkpoint history is malformed") from exc
        return histories

    @staticmethod
    def _dispatch_members(history):
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        durable_members = {}
        for checkpoint, members, _, _, _ in history.values():
            if not CheckpointRepository.verify(checkpoint):
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown historical intent checkpoint hash is invalid")
            for key, item in members.items():
                if key in durable_members and durable_members[key] != item:
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown durable intent changed across checkpoints")
                durable_members[key] = item
        return durable_members

    async def _verify_dispatch_order(self, context, generation, batch_id, history, batch, call_rows, required_calls):
        from uuid import UUID

        from deepresearch_agent.agents.multi_agent.core.plan_spec import TaskNode
        from deepresearch_agent.agents.multi_agent.executor.base_executor import BaseExecutor
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        def reject(message):
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown " + message)

        try:
            canonical_batch_id = str(UUID(batch_id))
            tasks = {item.attempt_key: TaskNode.model_validate(item.task) for item in batch}
        except (TypeError, ValueError) as exc:
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown dispatch members are malformed") from exc
        if (canonical_batch_id != batch_id or any(
            item.plan_generation != generation or item.attempt not in (1, 2) or item.batch_pos is None
            for item in batch
        )):
            reject("dispatch batch identity, positions or members are invalid")
        initial_members = {item.batch_pos: tasks[item.attempt_key].task_id for item in batch if item.attempt == 1}
        if (sorted(initial_members) != list(range(sum(item.attempt == 1 for item in batch)))
                or any(initial_members.get(item.batch_pos) != tasks[item.attempt_key].task_id for item in batch)):
            reject("dispatch batch has missing or conflicting initial positions")
        expected = tasks.keys()
        expected_calls = {
            f"call-{context.run_id}-{tasks[item.attempt_key].task_id}-a{item.attempt}": item.attempt_key
            for item in batch
        }
        intent_by_attempt = {}
        terminal_by_call = {}
        terminal_references = []
        async with self.runs.database.sessions() as session:
            events = list(await session.scalars(select(RunEventModel).where(
                RunEventModel.run_id == context.run_id,
                RunEventModel.event_type.in_((_DISPATCH_INTENT, _TOOL_TERMINAL)),
            ).order_by(RunEventModel.event_id)))
        for event in events:
            try:
                payload = json.loads(event.payload_json)
                if not isinstance(payload, dict):
                    reject("dispatch order event has no object payload")
            except (TypeError, ValueError) as exc:
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown malformed dispatch order event") from exc
            version = payload.pop("schema_version", None)
            if event.stage != "executing" or event.schema_version != EVENT_SCHEMA_VERSION or version != EVENT_SCHEMA_VERSION:
                reject("dispatch order event has invalid stage or version")
            if event.event_type == _TOOL_TERMINAL:
                call_id = payload.get("tool_call_id")
                if not isinstance(call_id, str):
                    reject("terminal event has invalid call ID")
                terminal_references.append((call_id, payload.get("intent_event_id")))
                if call_id in expected_calls:
                    if call_id in terminal_by_call:
                        reject("terminal dispatch order proof is duplicated")
                    terminal_by_call[call_id] = (event.event_id, payload)
                continue

            listed = payload.get("members")
            if not isinstance(listed, list) or any(
                not isinstance(member, dict) or not isinstance(member.get("attempt_key"), str)
                or not isinstance(member.get("tool_call_id"), str) for member in listed
            ):
                reject("intent event has invalid members")
            if payload.get("batch_id") != batch_id:
                if any(member.get("attempt_key") in expected or member.get("tool_call_id") in expected_calls
                       for member in listed):
                    reject("dispatch intent identifies a different batch for the same attempt")
                continue
            checkpoint_id = payload.get("checkpoint_id")
            if not isinstance(checkpoint_id, str) or checkpoint_id not in history:
                reject("dispatch intent has no bound historical checkpoint")
            checkpoint, members, committed, state, loop = history[checkpoint_id]
            if (checkpoint.stage != "executing" or state.get("status") != "executing"
                    or state.get("run_id") != context.run_id or state.get("plan_version") != generation
                    or loop.get("phase") != "act" or loop.get("observed_unknowns", []) != []
                    or set(members) & set(committed)
                    or (all(item.attempt == 1 for item in members.values()) and expected & set(committed))):
                reject("dispatch intent references incompatible executing state")
            if json_text(payload) != json_text(_intent_payload(checkpoint, generation, list(members.values()))):
                reject("dispatch intent does not match its frozen checkpoint and request")
            for key in members:
                if key in intent_by_attempt:
                    reject("dispatch intent proof is duplicated")
                intent_by_attempt[key] = event.event_id

        initial_keys = {item.attempt_key for item in batch if item.attempt == 1}
        if (intent_by_attempt.keys() != expected
                or len({intent_by_attempt[key] for key in initial_keys}) != 1):
            reject("batch lacks independent dispatch intent for its exact ordered attempts")

        intent_ids = set(intent_by_attempt.values())
        if any(type(intent_id) is int and intent_id in intent_ids
               and intent_by_attempt.get(expected_calls.get(call_id)) != intent_id
               for call_id, intent_id in terminal_references):
            reject("terminal proof references an intent for a different call")

        rows_by_call = {row.tool_call_id: row for row in call_rows}
        terminal_order = {}
        for call_id, key in expected_calls.items():
            terminal = terminal_by_call.get(call_id)
            row = rows_by_call.get(call_id)
            if terminal is None:
                if call_id in required_calls or (row is not None and row.status in {"completed", "failed"}):
                    reject("durable result lacks matching ordered terminal proof")
                continue
            intent_id = intent_by_attempt[key]
            task = tasks[key]
            if (row is None or terminal[0] <= intent_id or json_text(terminal[1]) != json_text(_terminal_payload(row, intent_id))
                    or row.run_id != context.run_id or row.task_id != task.task_id
                    or row.tool_name != task.task_type or row.source_mode != task.source_mode):
                reject("durable result lacks matching ordered terminal proof")
            self._read_terminal_result(row, strict=True)
            try:
                args = json.loads(row.args_json)
            except (TypeError, ValueError) as exc:
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown dispatch request is malformed") from exc
            if canonical_sha256(args) != canonical_sha256(BaseExecutor.build_default_inputs(None, task)):
                reject("terminal dispatch request differs from its frozen intent")
            terminal_order[call_id] = terminal[0]

        terminal_by_attempt = {key: terminal_order.get(call_id) for call_id, key in expected_calls.items()}
        prior_terminal_ids = [terminal_by_attempt[item.attempt_key] for item in batch if item.attempt == 1]
        for item in batch:
            if item.attempt == 1:
                continue
            key = item.attempt_key
            if any(order is None or order >= intent_by_attempt[key] for order in prior_terminal_ids):
                reject("retry intent does not follow the durable terminal prefix")
            prior_terminal_ids.append(terminal_by_attempt[key])
        return min(intent_ids), terminal_order

    async def _preflight_observed_unknown_batch(self, context) -> dict[str, Any]:
        """Build a read-only, all-or-nothing preview for a marked batch.

        This is deliberately not wired into execute_run: marker removal and
        recovery commits remain a separate, not-yet-enabled phase.
        """
        from copy import deepcopy
        from types import SimpleNamespace
        from uuid import UUID

        from deepresearch_agent.agents.multi_agent.core.plan_spec import TaskNode
        from deepresearch_agent.agents.multi_agent.core.rubric import TaskRubric
        from deepresearch_agent.harness.brief_gate import validate_action_admission
        from deepresearch_agent.harness.coreact_state import CoreActLoopState, ObservedUnknown, PendingAction
        from deepresearch_agent.harness.coreact_verifier import CoreActVerifier, VERIFIER_VERSION
        from deepresearch_agent.harness.errors import AppError, ErrorCode
        from deepresearch_agent.harness.policies import SourcePolicy
        from deepresearch_agent.persistence.models import CheckpointModel, RunModel
        from deepresearch_agent.persistence.repositories.trajectory import validate_persistent_id

        def reject(message: str, code: ErrorCode = ErrorCode.CONFIGURATION_INVALID) -> None:
            raise AppError(code, message)

        workflow_state = deepcopy(context.workflow_state)
        if not isinstance(workflow_state, dict):
            reject("observed_unknown checkpoint state is malformed")
        async def require_empty_marker_set() -> None:
            async with self.runs.database.sessions() as session:
                latest = await session.scalar(select(CheckpointModel).where(
                    CheckpointModel.run_id == context.run_id,
                ).order_by(CheckpointModel.version.desc()).limit(1))
            if latest is None:
                return
            if (latest.version != context.checkpoint_version
                    or hashlib.sha256(latest.state_json.encode("utf-8")).hexdigest() != latest.state_hash):
                reject("observed_unknown empty preflight does not match the latest durable checkpoint")
            try:
                latest_state = json.loads(latest.state_json)
                latest_loop = latest_state.get("workflow_state", {}).get("coreact", {})
                durable_markers = [ObservedUnknown.model_validate(value)
                                   for value in latest_loop.get("observed_unknowns", [])]
            except Exception as exc:
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown latest checkpoint is malformed") from exc
            if durable_markers:
                reject("observed_unknown marker set differs from the latest durable checkpoint")

        raw_loop = workflow_state.get("coreact")
        if not isinstance(raw_loop, dict):
            await require_empty_marker_set()
            return {"preflight_schema": "observed_unknown_preflight_v1", "run_id": context.run_id, "items": []}

        raw_markers = raw_loop.get("observed_unknowns", [])
        if not isinstance(raw_markers, list):
            reject("observed_unknown marker collection is malformed")
        try:
            markers = [ObservedUnknown.model_validate(item) for item in raw_markers]
        except Exception as exc:
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown marker is malformed") from exc
        raw_pending = raw_loop.get("pending_batch", [])
        if not isinstance(raw_pending, list):
            reject("observed_unknown pending batch is malformed")
        if not markers:
            await require_empty_marker_set()
            return {"preflight_schema": "observed_unknown_preflight_v1", "run_id": context.run_id, "items": []}

        def parse_pending(value: Any) -> PendingAction:
            if not isinstance(value, dict) or set(value) - set(PendingAction.model_fields):
                reject("observed_unknown pending action has unsupported fields")
            return PendingAction.model_validate(value)

        try:
            pending_items = [parse_pending(item) for item in raw_pending]
            if raw_loop.get("pending_action") is not None:
                pending_items.append(parse_pending(raw_loop["pending_action"]))
        except Exception as exc:
            if isinstance(exc, AppError):
                raise
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown pending action is malformed") from exc

        pending_by_key: dict[str, PendingAction] = {}
        for item in pending_items[:len(raw_pending)]:
            if item.attempt_key in pending_by_key:
                reject("observed_unknown pending batch has duplicate attempts")
            pending_by_key[item.attempt_key] = item
        for item in pending_items[len(raw_pending):]:
            prior = pending_by_key.get(item.attempt_key)
            if prior is not None and prior.model_dump(mode="json") != item.model_dump(mode="json"):
                reject("observed_unknown pending action has conflicting duplicate identities")
            pending_by_key[item.attempt_key] = item

        marker_keys: set[str] = set()
        matched: list[tuple[ObservedUnknown, PendingAction, TaskNode, TaskRubric]] = []
        for marker in markers:
            key = f"action_{marker.task_id}#a{marker.attempt}"
            if key in marker_keys:
                reject("observed_unknown marker collection has duplicate attempts")
            marker_keys.add(key)
            if marker.run_id != context.run_id or marker.action_id != f"action_{marker.task_id}":
                reject("observed_unknown marker identity does not match the current run")
            if marker.reason != "DISPATCH_OUTCOME_UNKNOWN":
                reject("observed_unknown marker reason is not supported")
            pending = pending_by_key.get(key)
            if pending is None:
                reject("observed_unknown marker has no matching frozen pending action")
            try:
                task = TaskNode.model_validate(pending.task)
                rubric = TaskRubric.model_validate(pending.rubric)
            except Exception as exc:
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown pending task or rubric is malformed") from exc
            if (task.task_id != marker.task_id or rubric.task_id != task.task_id
                    or marker.plan_generation != context.plan_version
                    or pending.plan_generation != marker.plan_generation
                    or marker.query_fingerprint != canonical_sha256(task.parameters)):
                reject("observed_unknown marker does not match its frozen task request")
            matched.append((marker, pending, task, rubric))

        batch_ids = {pending.batch_id for _, pending, _, _ in matched}
        if len(batch_ids) != 1 or not isinstance(next(iter(batch_ids)), str) or not next(iter(batch_ids)):
            reject("observed_unknown markers do not belong to one frozen batch")
        batch_id = next(iter(batch_ids))
        try:
            if str(UUID(batch_id)) != batch_id:
                reject("observed_unknown batch identity is not a canonical UUID")
        except (TypeError, ValueError) as exc:
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown batch identity is malformed") from exc
        if any(item.batch_id != batch_id for item in pending_by_key.values()):
            reject("observed_unknown pending actions have conflicting frozen batch identities")

        committed = raw_loop.get("committed_action_attempts", [])
        if (not isinstance(committed, list) or any(not isinstance(value, str) for value in committed)
                or len(committed) != len(set(committed))):
            reject("observed_unknown committed-attempt cursor is malformed")
        committed_keys = set(committed)
        if marker_keys & committed_keys:
            reject("observed_unknown marker conflicts with an already committed attempt")

        checkpoint_version = context.checkpoint_version
        if type(checkpoint_version) is not int or checkpoint_version < 2:
            reject("observed_unknown batch lacks a prior durable intent checkpoint")
        async with self.runs.database.sessions() as session:
            checkpoints = list(await session.scalars(
                select(CheckpointModel).where(CheckpointModel.run_id == context.run_id)
                .order_by(CheckpointModel.version),
            ))
        target_checkpoint = next((row for row in checkpoints if row.version == checkpoint_version), None)
        if (target_checkpoint is None or not checkpoints or checkpoints[-1].version != checkpoint_version
                or hashlib.sha256(target_checkpoint.state_json.encode("utf-8")).hexdigest() != target_checkpoint.state_hash):
            reject("observed_unknown current checkpoint is missing, stale, or damaged")
        try:
            target_state = json.loads(target_checkpoint.state_json)
            target_workflow = target_state.get("workflow_state") if isinstance(target_state, dict) else None
            target_loop = target_workflow.get("coreact") if isinstance(target_workflow, dict) else None
            durable_markers = [ObservedUnknown.model_validate(item) for item in target_loop.get("observed_unknowns", [])]
            durable_pending = [PendingAction.model_validate(item) for item in target_loop.get("pending_batch", [])]
            if target_loop.get("pending_action") is not None:
                durable_pending.append(PendingAction.model_validate(target_loop["pending_action"]))
        except Exception as exc:
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown current checkpoint state is malformed") from exc
        def marker_set(items):
            result = {}
            for item in items:
                value = item.model_dump(mode="json")
                key = value["action_id"] + f"#a{item.attempt}"
                if key in result:
                    reject("observed_unknown checkpoint has duplicate markers")
                result[key] = value
            return result
        def pending_map(items):
            result = {}
            for item in items:
                prior = result.get(item.attempt_key)
                value = item.model_dump(mode="json")
                if prior is not None and prior != value:
                    reject("observed_unknown checkpoint has conflicting duplicate pending actions")
                result[item.attempt_key] = value
            return result
        if (marker_set(durable_markers) != marker_set(markers)
                or pending_map(durable_pending) != pending_map(pending_items)):
            reject("observed_unknown marker set or frozen input differs from the latest durable checkpoint")

        histories = self._dispatch_histories(checkpoints[:-1])
        history_snapshots = histories.get(batch_id, {})
        durable_members = self._dispatch_members(history_snapshots)
        current_keys = set(pending_by_key)
        if not current_keys.issubset(durable_members):
            reject("observed_unknown current intent has no independent durable predecessor")
        if any(pending_by_key[key].model_dump(mode="json") != durable_members[key].model_dump(mode="json")
               for key in current_keys):
            reject("observed_unknown current intent conflicts with its durable predecessor")
        represented_keys = current_keys | committed_keys | marker_keys
        if any(key not in represented_keys for key in durable_members):
            reject("observed_unknown checkpoint omitted a durable batch action from intent and cursor")
        batch_members = list(durable_members.values())
        if any(item.batch_id != batch_id for item in batch_members):
            reject("observed_unknown pending actions have conflicting frozen batch identities")

        durable_committed = []
        for _, _, snapshot_committed, _, _ in history_snapshots.values():
            batch_cursor = [key for key in snapshot_committed if key in durable_members]
            if batch_cursor[:len(durable_committed)] != durable_committed:
                reject("observed_unknown durable action cursor moved backward or changed order")
            durable_committed = batch_cursor
        current_committed = [key for key in committed if key in durable_members]
        if current_committed != durable_committed:
            reject("observed_unknown current cursor conflicts with durable action history")

        frozen_baseline = None
        frozen_ledger_ids = None
        initial_tasks: dict[int, TaskNode] = {}
        tasks_by_attempt: dict[str, TaskNode] = {}
        expected_policy = {
            "mode": "deterministic", "verifier_version": VERIFIER_VERSION,
            "semantic_allowed": False, "semantic_required": False,
            "rubric_semantic_check": False,
        }
        for item in batch_members:
            try:
                task = TaskNode.model_validate(item.task)
                rubric = TaskRubric.model_validate(item.rubric)
            except Exception as exc:
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown batch member is malformed") from exc
            if (type(item.batch_pos) is not int or item.batch_pos < 0
                    or item.plan_generation != context.plan_version
                    or item.verifier_policy != expected_policy
                    or item.verifier_policy.get("semantic_allowed") is not False
                    or item.verifier_policy.get("semantic_required") is not False
                    or item.verifier_policy.get("rubric_semantic_check") is not False
                    or rubric.task_id != task.task_id or rubric.semantic_check is not False):
                reject("observed_unknown batch member lacks a supported deterministic freeze")
            if item.attempt not in (1, 2) or set(item.task) - set(TaskNode.model_fields):
                reject("observed_unknown batch member has an unsupported attempt or task shape")
            validate_persistent_id(task.task_id, field="task_id")
            validate_persistent_id(f"call-{context.run_id}-{task.task_id}-a{item.attempt}", field="tool_call_id")
            validate_action_admission(context, task)
            tasks_by_attempt[item.attempt_key] = task
            if item.attempt == 1:
                if item.batch_pos in initial_tasks:
                    reject("observed_unknown batch has duplicate initial positions")
                initial_tasks[item.batch_pos] = task
            if (not isinstance(item.batch_executed_queries, list)
                    or any(not isinstance(value, str) or not value.strip() for value in item.batch_executed_queries)
                    or len(item.batch_executed_queries) > 10
                    or len(set(item.batch_executed_queries)) != len(item.batch_executed_queries)
                    or not isinstance(item.batch_prior_ledger_ids, list)
                    or any(not isinstance(value, str) or not value for value in item.batch_prior_ledger_ids)
                    or item.batch_prior_ledger_ids != sorted(set(item.batch_prior_ledger_ids))):
                reject("observed_unknown batch query or ledger baseline is malformed")
            baseline = tuple(item.batch_executed_queries)
            ledger_ids = tuple(item.batch_prior_ledger_ids)
            if frozen_baseline is None:
                frozen_baseline, frozen_ledger_ids = baseline, ledger_ids
            elif (baseline, ledger_ids) != (frozen_baseline, frozen_ledger_ids):
                reject("observed_unknown batch has conflicting frozen verifier inputs")

        if sorted(initial_tasks) != list(range(len(initial_tasks))):
            reject("observed_unknown batch history order or retry provenance is unsupported")
        for item in batch_members:
            initial_task = initial_tasks.get(item.batch_pos)
            task = tasks_by_attempt[item.attempt_key]
            if initial_task is None or initial_task.model_dump(exclude={"description", "parameters", "status", "attempt"}) != (
                task.model_dump(exclude={"description", "parameters", "status", "attempt"})
            ):
                reject("observed_unknown retry lacks its frozen prior attempt")

        def history_order(item: PendingAction) -> tuple[int, int]:
            # The runner merges all initial results before serial corrections.
            return item.attempt, item.batch_pos

        ordered = sorted(matched, key=lambda entry: history_order(entry[1]))
        first_marker = history_order(ordered[0][1])
        last_marker = history_order(ordered[-1][1])
        batch_ordered = sorted(batch_members, key=history_order)
        batch_commits = [key for key in committed if key in tasks_by_attempt]
        if (batch_commits != [item.attempt_key for item in batch_ordered if item.attempt_key in committed_keys]
                or any(item.attempt_key in committed_keys and history_order(item) > first_marker
                       for item in batch_ordered)):
            reject("observed_unknown batch has a conflicting committed attempt order")
        task_ids = {task.task_id for task in initial_tasks.values()}
        attempt_by_call_id = {
            f"call-{context.run_id}-{tasks_by_attempt[item.attempt_key].task_id}-a{item.attempt}": item.attempt_key
            for item in batch_ordered
        }
        if last_marker[0] == 2:
            if len(marker_keys) != 1:
                reject("observed_unknown retry history has conflicting markers")
            prior_attempts = [item.attempt_key for item in batch_ordered if history_order(item) < last_marker]
            if not prior_attempts or batch_commits[-len(prior_attempts):] != prior_attempts:
                reject("observed_unknown retry lacks a complete committed batch prefix")
        if any(key in committed_keys and key not in tasks_by_attempt
               for task_id in task_ids for key in (f"action_{task_id}#a1", f"action_{task_id}#a2")):
            reject("observed_unknown batch omits an executed attempt from its frozen history")

        async with self.runs.database.sessions() as session:
            run = await session.get(RunModel, context.run_id)
            if (run is None or run.source_mode != context.source_mode.value
                    or run.status not in {"executing", "interrupted", "paused"}
                    or run.current_stage != "executing"):
                reject("observed_unknown run row is missing or conflicting")
            plans = list(await session.scalars(select(PlanModel).where(PlanModel.run_id == context.run_id)))
            if (not plans or type(context.plan_version) is not int
                    or context.plan_version < 1
                    or max(plan.version for plan in plans) != context.plan_version):
                reject("observed_unknown plan generation is not current")
            plan_by_id = {plan.plan_id: plan for plan in plans if plan.version == context.plan_version}
            if len(plan_by_id) != 1:
                reject("observed_unknown current plan identity is ambiguous")
            current_plan = next(iter(plan_by_id.values()))
            if current_plan.status != "executing":
                reject("observed_unknown current plan is not in executing state")
            task_rows = {row.task_id: row for row in await session.scalars(
                select(TaskModel).where(TaskModel.task_id.in_(task_ids)),
            )} if task_ids else {}
            call_rows = list(await session.scalars(select(ToolCallModel).where(
                ToolCallModel.run_id == context.run_id, ToolCallModel.task_id.in_(task_ids),
            )))
            if any(row.tool_call_id not in attempt_by_call_id for row in call_rows):
                reject("observed_unknown batch has an L1 outside its frozen attempt history")
            batch_evidence_rows = list(await session.scalars(select(EvidenceModel).where(
                EvidenceModel.run_id == context.run_id, EvidenceModel.task_id.in_(task_ids),
            )))
            if set(frozen_ledger_ids or ()) & {row.evidence_id for row in batch_evidence_rows}:
                reject("observed_unknown frozen ledger prefix contains a later batch member")
            for position, task in initial_tasks.items():
                task_row = task_rows.get(task.task_id)
                if (task_row is None or task_row.run_id != context.run_id
                        or task_row.plan_id != current_plan.plan_id
                        or task_row.task_type != task.task_type
                        or task_row.source_mode != task.source_mode
                        or task_row.status not in {"pending", "running", "completed", "failed"}):
                    reject("observed_unknown task is not registered under the current plan")
                try:
                    stored_task_json = json.loads(task_row.task_json)
                    stored_task = TaskNode.model_validate(stored_task_json)
                except (TypeError, ValueError) as exc:
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "observed_unknown registered task is malformed") from exc
                requests = [tasks_by_attempt[item.attempt_key] for item in batch_ordered if item.batch_pos == position]
                if (not isinstance(stored_task_json, dict)
                        or set(stored_task_json) - set(TaskNode.model_fields)
                        or all(stored_task.model_dump(mode="json", exclude={"status", "attempt"})
                               != request.model_dump(mode="json", exclude={"status", "attempt"})
                               for request in requests)):
                    reject("observed_unknown registered task does not match its frozen request")

        # Reuse the established strict L1, Artifact and Evidence checks, but only
        # on a temporary loop. Missing/prepared rows are explicitly rejected below.
        if self.trajectory is None:
            reject("observed_unknown preflight requires the registered trajectory repository")
        isolated_loop = CoreActLoopState(pending_batch=[item.model_copy(deep=True) for item in batch_ordered])
        isolated_driver = SimpleNamespace(coreact_loop=isolated_loop)
        await self._recover_partial_attempts(context, isolated_driver, observed_batch=True)
        recovered = isolated_driver._recovered_attempts
        required_keys = marker_keys | (committed_keys & tasks_by_attempt.keys())
        required_keys.update(item.attempt_key for item in batch_ordered if history_order(item) < last_marker)
        if not required_keys.issubset(recovered):
            reject("observed_unknown batch history contains a missing or non-terminal L1 record")
        if any(attempt_by_call_id.get(row.tool_call_id) not in recovered for row in batch_evidence_rows):
            reject("observed_unknown batch Evidence has no proven L1 owner", ErrorCode.ARTIFACT_INTEGRITY_FAILED)
        if any(
            item.attempt == 2 and history_order(item) > first_marker and item.attempt_key in recovered
            for item in batch_ordered
        ):
            reject("observed_unknown retry history contains an execution after its barrier")

        # Keep the provenance check tied to the same L1 content the preview uses.
        for row in call_rows:
            record = recovered.get(attempt_by_call_id[row.tool_call_id])
            if record is None:
                if row.status != "prepared":
                    reject("observed_unknown durable result changed during preflight")
            else:
                call = record.tool_calls[0]
                if (row.status != ("failed" if call.status == "failed" else "completed")
                        or json.loads(row.args_json) != call.args
                        or self._read_terminal_result(row, strict=True) != call.result):
                    reject("observed_unknown durable result changed during preflight")
        first_intent, terminal_orders = await self._verify_dispatch_order(
            context, context.plan_version, batch_id, history_snapshots, batch_ordered, call_rows,
            {call_id for call_id, key in attempt_by_call_id.items() if key in recovered},
        )

        await self._verify_observed_batch_evidence(
            context, recovered, attempt_by_call_id, committed_keys, set(frozen_ledger_ids or ()),
            histories, batch_id, first_intent, terminal_orders,
        )

        source_tools: set[str] = set()
        for mode in context.effective_sources:
            source_tools.update(SourcePolicy.SOURCE_TASK_TYPES.get(mode, set()))
        verifier = CoreActVerifier(version=VERIFIER_VERSION)
        preview_items: list[dict[str, Any]] = []
        markers_by_attempt = {pending.attempt_key: (marker, task, rubric)
                              for marker, pending, task, rubric in ordered}
        preceding_evidence_ids = set(frozen_ledger_ids or ())
        executed_queries = set(frozen_baseline or ())
        for pending in batch_ordered:
            if pending.attempt_key not in recovered:
                # A later pending action contributes neither a verdict nor evidence.
                continue
            record = recovered[pending.attempt_key]
            current_evidence_ids = {
                str(item.result_id) for item in record.evidence if getattr(item, "result_id", None)
            }
            marker_entry = markers_by_attempt.get(pending.attempt_key)
            if marker_entry is not None:
                marker, task, rubric = marker_entry
                verdict = verifier.verify(
                    rubric=rubric, task=task, records=[record],
                    ledger_ids=preceding_evidence_ids | current_evidence_ids,
                    executed_queries=executed_queries, allowed_tools=source_tools,
                    semantic_allowed=False, semantic_required=False,
                )
                verdict.attempt = pending.attempt
                if not record.evidence:
                    verdict.passed = False
                    verdict.retry_reason = verdict.retry_reason or "no_evidence"
                preview_items.append({
                    "marker": marker.model_dump(mode="json"),
                    "batch_pos": pending.batch_pos,
                    "attempt": pending.attempt,
                    "attempt_key": pending.attempt_key,
                    "task_id": task.task_id,
                    "tool_call_id": record.tool_calls[0].tool_call_id,
                    "task": task.model_dump(mode="json"),
                    "rubric": rubric.model_dump(mode="json"),
                    "batch_executed_queries": list(pending.batch_executed_queries or []),
                    "batch_prior_ledger_ids": list(pending.batch_prior_ledger_ids or []),
                    "result": deepcopy(record.tool_calls[0].result),
                    "evidence": [deepcopy(item.to_dict()) for item in record.evidence],
                    "verdict_ledger_ids": sorted(preceding_evidence_ids | current_evidence_ids),
                    "verdict": verdict.model_dump(mode="json"),
                    "verifier_policy": dict(pending.verifier_policy or {}),
                })
            preceding_evidence_ids.update(current_evidence_ids)

        return {
            "preflight_schema": "observed_unknown_preflight_v1",
            "run_id": context.run_id,
            "plan_generation": context.plan_version,
            "batch_id": batch_id,
            "items": preview_items,
        }

    async def _persist_execution(
        self, context: RunContext, driver: Any, budget: BudgetManager, *, allow_artifact_registration: bool = True,
    ) -> None:
        owner = execution_owner.get()
        events = []
        artifact_proof_claims: list[tuple[str, str, str, str, str]] = []
        artifact_id_changes: list[tuple[dict[str, Any], str]] = []
        evidence_state_changes = []
        prior_usage = budget.usage.model_dump()
        try:
            async with self.runs.database.transaction() as session:
                run = await self.runs.fence(session, context.run_id, owner, context.status.value)
                await self._persist_execution_in_transaction(
                    session, context, driver, budget, events,
                    allow_artifact_registration=allow_artifact_registration,
                    artifact_proof_claims=artifact_proof_claims, artifact_id_changes=artifact_id_changes,
                    evidence_state_changes=evidence_state_changes,
                )
                run.usage_json = json_text(budget.snapshot())
        except BaseException:
            self._rollback_execution_memory(
                budget, prior_usage, artifact_id_changes, evidence_state_changes, artifact_proof_claims,
            )
            raise
        for event in events:
            await self.events.broadcast_committed(event)

    @staticmethod
    def _token_usage_total(usage: dict[str, Any] | None) -> int:
        """Normalize provider usage without double-counting a reported total."""
        values = usage or {}
        for key in ("total_tokens", "total", "tokens"):
            if values.get(key) is not None:
                return max(0, int(values[key]))
        input_tokens = next(
            (max(0, int(values[key])) for key in ("input_tokens", "prompt_tokens", "prompt", "input") if values.get(key) is not None),
            0,
        )
        output_tokens = next(
            (max(0, int(values[key])) for key in ("output_tokens", "completion_tokens", "completion", "output") if values.get(key) is not None),
            0,
        )
        if input_tokens or output_tokens:
            return input_tokens + output_tokens
        return sum(max(0, int(value or 0)) for value in values.values())

    async def _save_report_artifact(self, context: RunContext) -> None:
        if self.artifact_store is None:
            return
        artifact = self.artifact_store.write_text(f"{context.run_id}/report/final.md", context.report or "", mime_type="text/markdown; charset=utf-8")
        if self.artifact_repository is not None:
            await self.artifact_repository.record(artifact, run_id=context.run_id)

    def _apply_artifact_edit(self, context: RunContext, generated_report: str) -> str:
        contract = context.context_snapshot.get("artifact_edit")
        if not contract:
            return generated_report
        if self.artifact_store is None:
            raise ValueError("Artifact edit requires an ArtifactStore")
        # 基线被篡改时宁可失败也不能盲目替换章节（摘要随 contract 下发）
        base_report = self.artifact_store.read_verified(contract["relative_path"], contract.get("base_sha256", "")).decode("utf-8")
        return ArtifactEditContextBuilder.apply_replacement(
            base_report, contract, generated_report,
            citation_mapping=contract.get("citation_mapping"),
        )

    async def _prepare_artifact_edit(self, context: RunContext) -> None:
        """BC-04：校验修订契约、把基线引用合法归入新 Run 并建立 citation mapping。

        - 基线必须是同一会话的 completed Run，artifact 路径/摘要与登记一致；
        - 保留章节（含首个标题前的导语）引用的证据必须存在于基线 Run 账本；
        - 为每条旧证据创建**新 ID** 的继承行（provenance 指向基线），不改写/移动
          基线行；
        - 映射写入契约，`apply_replacement` 据此改写保留章节里的旧引用，使新 Run
          的 citation_integrity/claim_support 能针对当前 Run 证据通过。
        """
        contract = context.context_snapshot.get("artifact_edit")
        if not isinstance(contract, dict):
            return
        from deepresearch_agent.harness.errors import AppError, ErrorCode

        if self.artifact_store is None or self.artifact_repository is None or self.evidence_repository is None:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订缺少 artifact/evidence 依赖")
        if contract.get("schema_version") != ArtifactEditContextBuilder.CONTRACT_SCHEMA_VERSION:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订契约版本不受支持")
        if contract.get("operation") != "replace_section":
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订操作必须是 replace_section")
        base_run_id = str(contract.get("base_run_id") or "")
        if not base_run_id or base_run_id == context.run_id:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订目标无效：缺少合法基线 Run")
        base_run = await self.runs.get(base_run_id)
        if (
            base_run is None or base_run.session_id != context.session_id
            or base_run.status != "completed"
        ):
            raise AppError(
                ErrorCode.ARTIFACT_INTEGRITY_FAILED,
                "修订目标必须是同一会话的已完成 Run（拒绝跨会话/未完成基线）",
            )
        artifact = await self.artifact_repository.get_report(base_run_id)
        if artifact is None or artifact.relative_path != contract.get("relative_path"):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订基线 artifact 不存在或路径不一致")
        declared_artifact_id = contract.get("artifact_id")
        if not isinstance(declared_artifact_id, str) or not declared_artifact_id:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订契约缺少 artifact_id")
        if declared_artifact_id != artifact.artifact_id:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订基线 artifact_id 与登记不一致")
        if contract.get("base_sha256") != artifact.sha256:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订基线摘要与登记不一致")
        base_report = self.artifact_store.read_verified(artifact.relative_path, artifact.sha256).decode("utf-8")
        sections = ArtifactEditContextBuilder.parse_sections(base_report)
        headings = [section.heading for section in sections]
        if len(headings) != len(set(headings)):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订基线存在重复章节标题，无法判定目标")
        outline = contract.get("outline")
        if not isinstance(outline, list) or [str(item) for item in outline] != headings:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订契约 outline 与基线章节不一致")
        target_heading = str(contract.get("target_heading") or "")
        targets = [section for section in sections if section.heading == target_heading]
        if len(targets) != 1:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订目标章节在基线中不存在或不唯一")
        target = targets[0]
        expected_target = contract.get("target_sha256")
        if not isinstance(expected_target, str) or not expected_target:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订契约缺少 target_sha256")
        if expected_target != target.sha256:
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订目标章节摘要已变化")

        # 保留集合必须与基线完全一致：缺失/空列表/多余标题都视为篡改
        actual_preserved = [section for section in sections if section.heading != target.heading]
        preserve_entries = contract.get("preserve_sections")
        if not isinstance(preserve_entries, list):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订 preserve_sections 形状非法")
        declared_headings = [
            str(item.get("heading", "")) for item in preserve_entries if isinstance(item, dict)
        ]
        if (
            len(preserve_entries) != len(actual_preserved)
            or sorted(declared_headings) != sorted(section.heading for section in actual_preserved)
        ):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订保留章节集合与基线不一致")
        by_heading = {section.heading: section for section in sections}
        for entry in preserve_entries:
            section = by_heading.get(str(entry.get("heading")))
            if section is None or section.sha256 != entry.get("sha256"):
                raise AppError(
                    ErrorCode.ARTIFACT_INTEGRITY_FAILED,
                    f"修订保留章节摘要与基线不一致: {entry.get('heading')}",
                )

        preserved_text = base_report.replace(target.content, "", 1)
        citations = sorted(set(ArtifactEditContextBuilder.CITATION.findall(preserved_text)))
        declared_citations = contract.get("base_citations")
        if (
            not isinstance(declared_citations, list)
            or sorted(str(item) for item in declared_citations) != citations
        ):
            raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "修订 base_citations 与基线内容不一致")
        base_evidence = await self.evidence_repository.list_for_run(base_run_id)
        by_id = {item.evidence_id: item for item in base_evidence}
        missing = [citation for citation in citations if citation not in by_id]
        if missing:
            raise AppError(
                ErrorCode.ARTIFACT_INTEGRITY_FAILED,
                "修订保留内容引用了基线 Run 账本之外的证据",
                details={"missing_evidence_ids": missing[:10]},
            )
        # S4：继承证据的通道必须 ⊆ 本次 Run 冻结集合；跨通道修订（集合收窄）
        # 在继承前显式拒绝，而不是到验收期才以 source_match 失败空转。
        from deepresearch_agent.harness.run_context import sources_from_config

        frozen = {mode.value for mode in sources_from_config(
            context.config_snapshot or {}, context.source_mode,
        )}
        outside_channels = sorted({
            str(by_id[citation].source_mode) for citation in citations
        } - frozen)
        if outside_channels:
            raise AppError(
                ErrorCode.ARTIFACT_INTEGRITY_FAILED,
                "修订基线证据通道超出本次 Run 冻结来源集合",
                details={"outside_channels": outside_channels, "frozen_sources": sorted(frozen)},
            )

        from datetime import datetime, timezone

        inherited_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        mapping: dict[str, str] = {}
        for old_id in citations:
            base = by_id[old_id]
            new_id = ArtifactEditContextBuilder.inherited_evidence_id(
                context.run_id, old_id, base.content_hash or "",
            )
            mapping[old_id] = new_id
            try:
                base_metadata = json.loads(base.metadata_json or "{}")
            except (TypeError, ValueError):
                base_metadata = {}
            metadata = {
                **(base_metadata if isinstance(base_metadata, dict) else {}),
                "inherited": True,
                "run_id": context.run_id,
                "origin_run_id": (base_metadata.get("run_id") if isinstance(base_metadata, dict) else None) or base_run_id,
                "base_run_id": base_run_id,
                "base_evidence_id": old_id,
                "base_task_id": base.task_id,
                "base_tool_call_id": base.tool_call_id,
                "base_content_hash": base.content_hash,
                "target_heading": target_heading,
                "inherited_at": inherited_at,
            }
            await self.evidence_repository.inherit(
                base, run_id=context.run_id, evidence_id=new_id, metadata=metadata,
            )

        updated = dict(contract)
        updated["citation_mapping"] = dict(sorted(mapping.items()))
        updated["base_citations"] = citations
        updated["inherited_evidence_ids"] = sorted(mapping.values())
        preserved: list[dict[str, Any]] = []
        for entry in contract.get("preserve_sections", []) or []:
            heading = entry.get("heading")
            section = next((item for item in sections if item.heading == heading), None)
            if section is None:
                raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "保留章节在基线中不存在")
            mapped_content = ArtifactEditContextBuilder.rewrite_citations(section.content, mapping)
            preserved.append({
                **entry,
                "mapped_sha256": hashlib.sha256(mapped_content.encode("utf-8")).hexdigest(),
            })
        updated["preserve_sections"] = preserved
        context.context_snapshot["artifact_edit"] = updated
