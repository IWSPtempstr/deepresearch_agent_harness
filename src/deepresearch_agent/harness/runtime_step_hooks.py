# 由 harness/runtime_execution.py 拆分（T-016），方法体与原位置逐行一致。
"""coreact 步级钩子工厂与暂停仲裁（原 _make_* 4 工厂 + _resolve_coreact_pause）。"""

import json
from typing import Any
from deepresearch_agent.harness.budgets import BudgetManager
from deepresearch_agent.harness.contracts import RunStatus
from deepresearch_agent.harness.errors import RunCancelled, RunLeaseLost
from deepresearch_agent.persistence.repositories.utils import utc_now_iso
from deepresearch_agent.harness.run_context import RunContext


class RuntimeStepHooksMixin:
    def _make_unknown_checkpoint(self, context: RunContext, *, owner: str = ""):
        """Persist only an observed-unknown marker checkpoint after fencing."""

        async def _checkpoint(current_driver: Any, prior_workflow_state: dict[str, Any]) -> None:
            from deepresearch_agent.persistence.repositories import CheckpointRepository

            staged_workflow_state = current_driver.snapshot()
            staged_context = context.model_copy(deep=True)
            staged_context.workflow_state = staged_workflow_state
            async with self.runs.database.transaction() as session:
                await self.runs.fence(session, context.run_id, owner, context.status.value)
                checkpoint = await CheckpointRepository.save_in_transaction(
                    session, context.run_id, "executing", staged_context.model_dump(mode="json"),
                )
            context.workflow_state = staged_workflow_state
            context.checkpoint_version = checkpoint.version

        return _checkpoint

    def _make_intent_persist(self, context: RunContext, driver: Any, *, owner: str = ""):
        """T-016 intent：动作派发前持久化 plan/task 行（running）与游标 checkpoint。"""

        async def _persist_intent(current_driver: Any) -> None:
            if self.trajectory is None:
                return
            from deepresearch_agent.persistence.repositories.trajectory import validate_persistent_id

            validate_persistent_id(context.run_id, field="run_id")
            loop = getattr(current_driver, "coreact_loop", None)
            pending = list(getattr(loop, "pending_batch", []) or [])
            action = getattr(loop, "pending_action", None)
            if action is not None and action not in pending:
                pending.append(action)
            for item in pending:
                task_id = item.task.get("task_id")
                validate_persistent_id(task_id, field="task_id")
                if type(item.attempt) is not int or item.attempt < 1:
                    raise ValueError("attempt must be a positive integer")
                validate_persistent_id(f"call-{context.run_id}-{task_id}-a{item.attempt}", field="tool_call_id")
            from backend.app.schemas import RunEventCreate
            from deepresearch_agent.harness.runtime_persistence import _DISPATCH_INTENT, _intent_payload
            from deepresearch_agent.persistence.repositories import CheckpointRepository, EventRepository

            staged_state = current_driver.snapshot()
            state = context.model_dump(mode="json")
            state["workflow_state"] = staged_state
            intent_event = None
            async with self.runs.database.transaction() as session:
                await self.runs.fence(session, context.run_id, owner, context.status.value)
                await self._persist_plan(context, current_driver, session=session)
                checkpoint = await CheckpointRepository.save_in_transaction(session, context.run_id, "executing", state)
                if (context.status is RunStatus.EXECUTING and pending
                        and pending[0].batch_id
                        and all(item.batch_id == pending[0].batch_id and item.batch_pos is not None
                                and item.plan_generation == context.plan_version for item in pending)):
                    intent_event = await EventRepository.append_in_transaction(session, RunEventCreate(
                        run_id=context.run_id, event_type=_DISPATCH_INTENT, stage="executing",
                        payload=_intent_payload(checkpoint, context.plan_version, pending),
                    ))
            context.workflow_state = staged_state
            context.checkpoint_version = checkpoint.version
            if intent_event is not None:
                await self.events.broadcast_committed(intent_event)

        return _persist_intent

    def _make_lease_probe(self, context: RunContext, owner: str):
        """T-016 fencing：动作边界校验租约仍归属本实例；失效即让位。"""

        async def _lease_held() -> bool:
            run = await self.runs.get(context.run_id)
            if run is not None and run.cancellation_requested:
                raise RunCancelled("Run 已请求取消")
            return bool(run and run.lease_owner == owner and run.lease_expires_at and run.lease_expires_at > utc_now_iso()
                        and (run.status == context.status.value or (run.status == "pausing" and (run.current_stage or "queued") == context.status.value)))

        return _lease_held

    def _make_step_commit(self, context: RunContext, driver: Any, budget: BudgetManager, *, owner: str = ""):
        """Build the per-action persistence callback for step-driven drivers."""
        last_published_step = {"value": -1}

        async def _step_commit(current_driver: Any) -> None:
            # 闭包捕获 owner 供 _commit_coreact_step 做 fencing 校验
            # Budget accounting is owned by the runtime; the driver only records
            # what it consumed so far.
            current_driver.context.budget_usage = budget.usage
            loop = getattr(current_driver, "coreact_loop", None)
            step_index = getattr(loop, "step_index", 0)
            event = None
            if step_index != last_published_step["value"]:
                event = {
                    "step_index": step_index,
                    "decisions_used": getattr(loop, "decisions_used", 0),
                    "remaining_tokens": budget.remaining_tokens(),
                }
            await self._commit_coreact_step(context, current_driver, budget, owner=owner, step_event=event)
            last_published_step["value"] = step_index

        return _step_commit

    def _make_action_commit(self, context: RunContext, driver: Any, budget: BudgetManager, *, owner: str = ""):
        """T-404：批内逐动作提交回调——只持久化，不发 step 事件。

        step 事件保持在批次边界（step_commit）；逐动作提交只做幂等落库，
        使崩溃恢复不丢已合并结果、不重做已提交动作。
        """

        async def _action_commit(current_driver: Any) -> None:
            current_driver.context.budget_usage = budget.usage
            await self._commit_coreact_step(context, current_driver, budget, owner=owner)

        return _action_commit

    def _make_pause_probe(self, context: RunContext):
        """Build the pause probe used at action boundaries by step drivers."""

        async def _pause_requested() -> bool:
            run = await self.runs.get(context.run_id)
            if run is None:
                return False
            if run.status == "pausing":
                return True
            snapshot = json.loads(run.config_snapshot_json or "{}")
            return bool(snapshot.get("pause_requested"))

        return _pause_requested

    async def _resolve_coreact_pause(self, context: RunContext) -> RunStatus:
        """Suspend at an action boundary, with cancellation taking precedence."""
        run = await self.runs.get(context.run_id)
        if run is not None and run.cancellation_requested:
            context.cancellation_requested = True
            from deepresearch_agent.harness.runtime_persistence import execution_owner

            if execution_owner.get() is not None:
                raise RunCancelled("Run 已请求取消")
            if context.status is not RunStatus.CANCELLING:
                await self._transition(context, RunStatus.CANCELLING, event_type="run.cancelling")
            await self._transition(context, RunStatus.CANCELLED, event_type="run.cancelled")
            return RunStatus.CANCELLED
        context.resume_from_status = RunStatus.EXECUTING
        # 先持久化续跑目标，再写 paused（见 _pause_at_safe_boundary 的崩溃窗口说明）
        from deepresearch_agent.harness.runtime_persistence import execution_owner

        if execution_owner.get() is None:
            await self.runs.set_pause_resume_status(context.run_id, "executing")
        await self._transition(context, RunStatus.PAUSED, event_type="run.paused")
        if execution_owner.get() is None:
            await self.runs.clear_pause_request(context.run_id)
        return RunStatus.PAUSED
