"""Runtime persistence for stage boundaries, action settlement, and artifacts."""
from __future__ import annotations


import json
import hashlib
from contextvars import ContextVar
from typing import Any
from backend.app.schemas import RunEventCreate
from sqlalchemy import select
from deepresearch_agent.harness.budgets import BudgetManager
from deepresearch_agent.harness.run_context import RunContext
from deepresearch_agent.context.artifact_edit import ArtifactEditContextBuilder
from deepresearch_agent.persistence.models import ArtifactModel, EvidenceModel, PlanModel, RunEventModel, TaskModel, ToolCallModel
from deepresearch_agent.persistence.repositories import CheckpointRepository, EventRepository, EvidenceRepository
from deepresearch_agent.persistence.repositories.utils import json_text, utc_now_iso


execution_owner = ContextVar("runtime_execution_owner", default=None)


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
                    existing.status = "failed" if call.status == "failed" else "completed"
                    existing.result_json = json_text(call.result) if call.result is not None else None
                    existing.error_code = "TOOL_FAILED" if call.status == "failed" else None
                    existing.completed_at = utc_now_iso()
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

    async def _recover_partial_attempts(self, context, driver):
        from deepresearch_agent.agents.multi_agent.core.execution_record import ExecutionRecord, ToolCall
        from deepresearch_agent.agents.multi_agent.core.retrieval_result import RetrievalResult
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
                try:
                    result = json.loads(row.result_json) if row.result_json else None
                except (TypeError, ValueError) as exc:
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "持久化工具结果无效") from exc
                saved = list(await session.scalars(select(EvidenceModel).where(
                    EvidenceModel.run_id == context.run_id, EvidenceModel.tool_call_id == call_id,
                )))
                entries = result.get("retrieval_results") if isinstance(result, dict) else None
                if row.status == "completed" and (not isinstance(result, dict) or not isinstance(entries, list)):
                    raise AppError(ErrorCode.CONFIGURATION_INVALID, "旧工具结果缺少可归属的检索记录")
                evidence = [RetrievalResult.from_dict(entry) for entry in entries or []]
                references = self._artifact_references(result)
                is_tavily = isinstance(result, dict) and result.get("provider") in {"tavily", "tavily_search"}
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
                    expected_path = f"{context.run_id}/tavily/{call_id}/{digest[:16]}.json"
                    if proof_version != "tavily_v1" or path != expected_path:
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Artifact 来源或路径不匹配")
                    artifact_row = (await session.execute(select(ArtifactModel).where(
                        ArtifactModel.relative_path == path,
                    ))).scalar_one_or_none()
                    expected_id = "art_" + hashlib.sha256(f"{path}:{digest}".encode("utf-8")).hexdigest()[:32]
                    if (artifact_row is None or artifact_row.run_id != context.run_id
                            or artifact_row.sha256 != digest or artifact_row.artifact_id != artifact_id
                            or (artifact_id != expected_id and not artifact_id.startswith("art_"))):
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Artifact 未注册或登记不一致")
                    raw_content = self.artifact_store.read_strict(path, digest)
                    if len(raw_content) != artifact_row.size_bytes:
                        raise AppError(ErrorCode.ARTIFACT_INTEGRITY_FAILED, "恢复 Artifact 文件长度与登记不一致")
                    self._verify_tavily_raw_evidence(result, entries or [], raw_content)
                assigned = self.evidence_ledger.assign(run_id=context.run_id, task_id=task.task_id, tool_call_id=call_id,
                                                       provider=str((result or {}).get("provider") or task.task_type), results=evidence)
                assigned_by_id = {data.evidence_id: data for _, data in assigned}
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
