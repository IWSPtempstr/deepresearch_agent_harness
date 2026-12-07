"""Session, message, run and event repositories."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from backend.app.schemas import MessageCreate, RunCreate, RunEventCreate, SessionCreate
from deepresearch_agent.harness.errors import AppError, ErrorCode
from deepresearch_agent.harness.sanitization import sanitize_error, sanitize_payload
from deepresearch_agent.harness.versioning import EVENT_SCHEMA_VERSION
from deepresearch_agent.persistence.database import Database
from deepresearch_agent.persistence.models import ContractCheckModel, MessageModel, RunEventModel, RunModel, SessionModel

from .utils import json_text, new_id, utc_now_iso


class SessionRepository:
    def __init__(self, database: Database):
        self.database = database

    async def create(self, data: SessionCreate) -> SessionModel:
        from backend.app.tenancy import current_tenant_id

        now = utc_now_iso()
        model = SessionModel(session_id=new_id("ses"), tenant_id=current_tenant_id(), title=data.title, status="active", created_at=now, updated_at=now)
        async with self.database.transaction() as session:
            session.add(model)
        return model

    async def freeze_memory_snapshot(self, session_id: str, snapshot: dict[str, Any], version: int) -> Optional[SessionModel]:
        """Persist the first curated-memory snapshot for a Session.

        The conditional update is deliberate: memory writes made later in the
        Session must not mutate its stable prompt prefix.
        """
        async with self.database.transaction() as session:
            await session.execute(
                update(SessionModel)
                .where(SessionModel.session_id == session_id, SessionModel.memory_snapshot_json.is_(None))
                .values(
                    memory_snapshot_json=json_text(snapshot),
                    memory_snapshot_version=version,
                    memory_snapshot_created_at=utc_now_iso(),
                    updated_at=utc_now_iso(),
                )
            )
            return await session.get(SessionModel, session_id)

    async def get(self, session_id: str, *, include_deleted: bool = False) -> Optional[SessionModel]:
        async with self.database.sessions() as session:
            query = select(SessionModel).where(SessionModel.session_id == session_id)
            if not include_deleted:
                query = query.where(SessionModel.deleted_at.is_(None))
            return (await session.execute(query)).scalar_one_or_none()

    async def list(self, *, limit: int = 30, offset: int = 0, include_archived: bool = False) -> list[SessionModel]:
        from backend.app.tenancy import DEFAULT_TENANT_ID, current_tenant_id

        limit = max(1, min(limit, 100))
        async with self.database.sessions() as session:
            query = select(SessionModel).where(SessionModel.deleted_at.is_(None))
            tenant_id = current_tenant_id()
            if tenant_id != DEFAULT_TENANT_ID:
                query = query.where(SessionModel.tenant_id == tenant_id)
            if not include_archived:
                query = query.where(SessionModel.status == "active")
            result = await session.execute(query.order_by(SessionModel.updated_at.desc()).limit(limit).offset(max(0, offset)))
            return list(result.scalars())

    async def count(self, *, include_archived: bool = False) -> int:
        async with self.database.sessions() as session:
            query = select(func.count()).select_from(SessionModel).where(SessionModel.deleted_at.is_(None))
            if not include_archived:
                query = query.where(SessionModel.status == "active")
            return int((await session.execute(query)).scalar_one())

    async def rename(self, session_id: str, title: str) -> bool:
        if not title.strip():
            raise ValueError("Session 标题不能为空")
        async with self.database.transaction() as session:
            result = await session.execute(update(SessionModel).where(SessionModel.session_id == session_id, SessionModel.deleted_at.is_(None)).values(title=title.strip()[:200], updated_at=utc_now_iso()))
            return result.rowcount == 1

    async def archive(self, session_id: str) -> bool:
        now = utc_now_iso()
        async with self.database.transaction() as session:
            result = await session.execute(update(SessionModel).where(SessionModel.session_id == session_id, SessionModel.deleted_at.is_(None)).values(status="archived", archived_at=now, updated_at=now))
            return result.rowcount == 1

    async def restore(self, session_id: str) -> bool:
        async with self.database.transaction() as session:
            result = await session.execute(
                update(SessionModel)
                .where(SessionModel.session_id == session_id, SessionModel.deleted_at.is_(None))
                .values(status="active", archived_at=None, updated_at=utc_now_iso())
            )
            return result.rowcount == 1

    async def soft_delete(self, session_id: str) -> bool:
        now = utc_now_iso()
        async with self.database.transaction() as session:
            result = await session.execute(update(SessionModel).where(SessionModel.session_id == session_id, SessionModel.deleted_at.is_(None)).values(status="deleted", deleted_at=now, updated_at=now))
            return result.rowcount == 1

    async def search(self, query: str, *, limit: int = 20) -> list[SessionModel]:
        from backend.app.tenancy import DEFAULT_TENANT_ID, current_tenant_id

        async with self.database.sessions() as session:
            ids = await self.database.search.search_session_ids(session, query, limit=limit)
            if not ids:
                return []
            statement = select(SessionModel).where(SessionModel.session_id.in_(ids), SessionModel.deleted_at.is_(None))
            tenant_id = current_tenant_id()
            if tenant_id != DEFAULT_TENANT_ID:
                statement = statement.where(SessionModel.tenant_id == tenant_id)
            return list((await session.execute(statement)).scalars())

    async def update_summary(self, session_id: str, summary: dict[str, Any]) -> bool:
        async with self.database.transaction() as session:
            result = await session.execute(update(SessionModel).where(SessionModel.session_id == session_id, SessionModel.deleted_at.is_(None)).values(summary_json=json_text(summary), updated_at=utc_now_iso()))
            return result.rowcount == 1


class MessageRepository:
    def __init__(self, database: Database):
        self.database = database

    async def append(self, data: MessageCreate) -> tuple[MessageModel, bool]:
        from backend.app.tenancy import current_tenant_id

        tenant_id = current_tenant_id()
        async with self.database.transaction() as session:
            if data.client_message_id:
                existing = (await session.execute(select(MessageModel).where(MessageModel.session_id == data.session_id, MessageModel.client_message_id == data.client_message_id))).scalar_one_or_none()
                if existing:
                    return existing, False
            model = MessageModel(message_id=new_id("msg"), tenant_id=tenant_id, session_id=data.session_id, run_id=data.run_id, client_message_id=data.client_message_id, role=data.role, content=data.content, metadata_json=json_text(data.metadata), created_at=utc_now_iso())
            session.add(model)
            return model, True

    async def get(self, message_id: str) -> Optional[MessageModel]:
        async with self.database.sessions() as session:
            return await session.get(MessageModel, message_id)

    async def get_by_client_id(self, session_id: str, client_message_id: str) -> Optional[MessageModel]:
        async with self.database.sessions() as session:
            return (await session.execute(
                select(MessageModel).where(
                    MessageModel.session_id == session_id,
                    MessageModel.client_message_id == client_message_id,
                )
            )).scalar_one_or_none()

    async def list_for_session(self, session_id: str, *, limit: int = 100, offset: int = 0) -> list[MessageModel]:
        async with self.database.sessions() as session:
            result = await session.execute(select(MessageModel).where(MessageModel.session_id == session_id).order_by(MessageModel.created_at).limit(max(1, min(limit, 500))).offset(max(0, offset)))
            return list(result.scalars())

    async def get_assistant_for_run(self, run_id: str) -> Optional[MessageModel]:
        async with self.database.sessions() as session:
            return (await session.execute(
                select(MessageModel).where(MessageModel.run_id == run_id, MessageModel.role == "assistant")
            )).scalar_one_or_none()

    async def search(self, query: str, *, session_id: Optional[str] = None, limit: int = 20) -> list[MessageModel]:
        async with self.database.sessions() as session:
            ids = await self.database.search.search_message_ids(session, query, session_id=session_id, limit=limit)
            if not ids:
                return []
            rows = list((await session.execute(select(MessageModel).where(MessageModel.message_id.in_(ids)))).scalars())
            rank = {message_id: index for index, message_id in enumerate(ids)}
            rows.sort(key=lambda item: rank.get(item.message_id, len(rank)))
            return rows


def _new_run_config(snapshot: dict[str, Any]) -> str:
    return json_text({**snapshot, "brief_gate_policy_version": 1, "brief_gate_required": True})


class RunRepository:
    ACTIVE_STATUSES = ("queued", "context_building", "planning", "executing", "reporting", "verifying", "retrying", "replanning", "pausing", "cancelling")
    NONTERMINAL_STATUSES = ACTIVE_STATUSES + ("interrupted", "paused", "needs_user_input")

    def __init__(self, database: Database, *, broadcast_committed=None):
        self.database = database
        self.broadcast_committed = broadcast_committed

    async def create(self, data: RunCreate) -> RunModel:
        from backend.app.tenancy import current_tenant_id

        now = utc_now_iso()
        model = RunModel(run_id=new_id("run"), tenant_id=current_tenant_id(), session_id=data.session_id, trigger_message_id=data.trigger_message_id, source_mode=data.source_mode.value, workflow_mode=data.workflow_mode.value, status="queued", config_snapshot_json=_new_run_config(data.config_snapshot), model_snapshot_json="{}", budget_json=json_text(data.budget), usage_json="{}", created_at=now, updated_at=now)
        try:
            async with self.database.transaction() as session:
                session.add(model)
        except IntegrityError as exc:
            raise AppError(ErrorCode.CONFLICT, "该消息已经关联 Run") from exc
        return model

    async def create_for_user_message(self, message: MessageCreate, run: RunCreate) -> tuple[MessageModel, RunModel, bool]:
        """Atomically apply idempotency, user message, queued Run and queued event."""
        from backend.app.tenancy import current_tenant_id

        if message.role != "user" or message.session_id != run.session_id:
            raise ValueError("原子创建仅接受同一 Session 的 user message")
        async with self.database.transaction() as session:
            if message.client_message_id:
                existing_message = (await session.execute(select(MessageModel).where(MessageModel.session_id == message.session_id, MessageModel.client_message_id == message.client_message_id))).scalar_one_or_none()
                if existing_message:
                    existing_run = (await session.execute(select(RunModel).where(RunModel.trigger_message_id == existing_message.message_id))).scalar_one()
                    if existing_message.content != message.content or existing_run.source_mode != run.source_mode.value or existing_run.workflow_mode != run.workflow_mode.value:
                        raise AppError(ErrorCode.IDEMPOTENCY_CONFLICT, "client_message_id 已被不同的消息或运行参数使用")
                    return existing_message, existing_run, False
            now = utc_now_iso()
            message_model = MessageModel(message_id=new_id("msg"), tenant_id=current_tenant_id(), session_id=message.session_id, client_message_id=message.client_message_id, role="user", content=message.content, metadata_json=json_text(message.metadata), created_at=now)
            run_model = RunModel(run_id=new_id("run"), tenant_id=message_model.tenant_id, session_id=run.session_id, trigger_message_id=message_model.message_id, source_mode=run.source_mode.value, workflow_mode=run.workflow_mode.value, status="queued", config_snapshot_json=_new_run_config(run.config_snapshot), model_snapshot_json="{}", budget_json=json_text(run.budget), usage_json="{}", created_at=now, updated_at=now)
            event_model = RunEventModel(run_id=run_model.run_id, event_type="run.queued", stage="queued", payload_json=json_text({"run_id": run_model.run_id, "schema_version": EVENT_SCHEMA_VERSION}), schema_version=EVENT_SCHEMA_VERSION, created_at=now)
            session.add(message_model)
            await session.flush()
            session.add(run_model)
            await session.flush()
            session.add(event_model)
            await session.flush()
            return message_model, run_model, True

    async def get(self, run_id: str) -> Optional[RunModel]:
        async with self.database.sessions() as session:
            return (await session.execute(select(RunModel).where(RunModel.run_id == run_id))).scalar_one_or_none()

    async def list_for_session(self, session_id: str, *, limit: int = 50, offset: int = 0) -> list[RunModel]:
        async with self.database.sessions() as session:
            result = await session.execute(select(RunModel).where(RunModel.session_id == session_id).order_by(RunModel.created_at.desc()).limit(max(1, min(limit, 200))).offset(max(0, offset)))
            return list(result.scalars())

    @staticmethod
    async def fence(session, run_id, owner, expected_stage):
        from deepresearch_agent.harness.errors import RunCancelled, RunLeaseLost

        now = utc_now_iso()
        guard = [RunModel.run_id == run_id, RunModel.lease_owner == owner, RunModel.lease_expires_at > now]
        if expected_stage is not None:
            guard.append(or_(RunModel.status == expected_stage, and_(RunModel.status == "pausing", func.coalesce(RunModel.current_stage, "queued") == expected_stage)))
        result = await session.execute(update(RunModel).where(*guard, RunModel.cancellation_requested == 0)
                                       .values(updated_at=RunModel.updated_at))
        if result.rowcount != 1:
            run = await session.get(RunModel, run_id)
            if run and run.lease_owner == owner and run.cancellation_requested:
                raise RunCancelled("Run 已请求取消")
            raise RunLeaseLost("Run 租约或执行阶段已改变")
        return await session.get(RunModel, run_id)

    async def update_status(self, run_id: str, *, status: str, current_stage: Optional[str] = None, error_code: Optional[str] = None, error_message: Optional[str] = None, usage: Optional[dict[str, Any]] = None) -> bool:
        """Persist a non-completion transition; completed uses complete_verified()."""
        if status == "completed":
            raise ValueError("completed 只能由 complete_verified() 在 Contract 门禁后写入")
        values: dict[str, Any] = {"status": status, "updated_at": utc_now_iso(), "error_code": error_code, "error_message": sanitize_error(error_message)}
        if current_stage is not None:
            values["current_stage"] = current_stage
        if usage is not None:
            values["usage_json"] = json_text(usage)
        if status == "context_building":
            values["started_at"] = utc_now_iso()
        if status in {"failed", "budget_exhausted", "cancelled"}:
            values["completed_at"] = utc_now_iso()
        async with self.database.transaction() as session:
            run = await session.get(RunModel, run_id)
            if run is None:
                return False
            pause_requested = bool(json.loads(run.config_snapshot_json or "{}").get("pause_requested"))
            if pause_requested and status in {
                "queued", "context_building", "planning", "executing",
                "reporting", "verifying", "retrying", "replanning",
            }:
                # A stage may finish after the pause request was accepted. Keep
                # the externally visible control state while still advancing
                # current_stage to the safe continuation point.
                values["status"] = "pausing"
            result = await session.execute(update(RunModel).where(RunModel.run_id == run_id).values(**values))
            return result.rowcount == 1

    async def update_usage(self, run_id: str, usage: dict[str, Any], *, owner=None, expected_stage=None) -> bool:
        """Refresh in-flight usage without changing status or clearing errors."""
        async with self.database.transaction() as session:
            if owner is not None:
                run = await self.fence(session, run_id, owner, expected_stage)
                run.usage_json = json_text(usage)
                run.updated_at = utc_now_iso()
                return True
            result = await session.execute(
                update(RunModel)
                .where(RunModel.run_id == run_id)
                .values(usage_json=json_text(usage), updated_at=utc_now_iso())
            )
            return result.rowcount == 1

    async def complete_verified(self, run_id: str, *, assistant_content: str, usage: dict[str, Any], owner=None,
                                checkpoint_state=None, broadcast=None) -> tuple[MessageModel, bool]:
        """Atomically enforce required checks, complete Run, and append one assistant message."""
        async with self.database.transaction() as session:
            run = (await self.fence(session, run_id, owner, "verifying") if owner is not None
                   else await session.get(RunModel, run_id))
            if run is None:
                raise ValueError(f"Run 不存在: {run_id}")
            checks = list((await session.execute(select(ContractCheckModel).where(ContractCheckModel.run_id == run_id, ContractCheckModel.required == 1))).scalars())
            if not checks or any(check.passed != 1 for check in checks):
                raise ValueError("required Completion Contract 未全部通过")
            existing = (await session.execute(select(MessageModel).where(MessageModel.run_id == run_id, MessageModel.role == "assistant"))).scalar_one_or_none()
            now = utc_now_iso()
            run.status = "completed"
            run.current_stage = "completed"
            run.error_code = run.error_message = None
            run.usage_json = json_text(usage)
            run.completed_at = now
            run.updated_at = now
            if existing is None:
                existing = MessageModel(
                    message_id=new_id("msg"), session_id=run.session_id, run_id=run_id,
                    client_message_id=None, role="assistant", content=assistant_content,
                    metadata_json=json_text({"verified": True}), created_at=now,
                )
                session.add(existing)
                await session.flush()
                created = True
            else:
                created = False
            event = None
            if checkpoint_state is not None:
                from .trajectory import CheckpointRepository

                await CheckpointRepository.save_in_transaction(session, run_id, "completed", checkpoint_state)
                event = await EventRepository.append_in_transaction(session, RunEventCreate(
                    run_id=run_id, event_type="run.completed", stage="completed", payload={"verified": True},
                ))
        if event is not None:
            await self._broadcast(event, broadcast)
        return existing, created

    async def update_model_snapshot(self, run_id: str, snapshot: dict[str, Any]) -> bool:
        async with self.database.transaction() as session:
            result = await session.execute(update(RunModel).where(RunModel.run_id == run_id).values(model_snapshot_json=json_text(snapshot), updated_at=utc_now_iso()))
            return result.rowcount == 1

    async def list_recoverable(self) -> list[RunModel]:
        async with self.database.sessions() as session:
            return list((await session.execute(select(RunModel).where(
                RunModel.status.in_(self.ACTIVE_STATUSES + ("interrupted",)),
                RunModel.cancellation_requested == 0,
                RunModel.lease_owner.is_(None),
            ))).scalars())

    async def count_by_status(self, status: str) -> int:
        """按状态统计 Run 数（T-003：WAITING_RUNS 指标用，worker 扫描轮次内调用）。"""
        async with self.database.sessions() as session:
            result = await session.execute(select(func.count()).select_from(RunModel).where(RunModel.status == status))
            return int(result.scalar() or 0)

    async def mark_expired_leases_interrupted(self) -> list[str]:
        now = utc_now_iso()
        expired_or_unowned = or_(RunModel.lease_owner.is_(None), self._expired_at(now))
        eligible = or_(
            RunModel.status.in_(self.ACTIVE_STATUSES),
            and_(RunModel.status.in_(self.NONTERMINAL_STATUSES), RunModel.cancellation_requested == 1),
        )
        async with self.database.sessions() as session:
            candidates = list((await session.execute(select(RunModel).where(eligible, expired_or_unowned))).scalars())
        interrupted = []
        for run in candidates:
            if run.cancellation_requested:
                await self._cancel_observed(run, require_requested=True)
                continue
            async with self.database.transaction() as session:
                result = await session.execute(update(RunModel).where(
                    RunModel.run_id == run.run_id, RunModel.status == run.status,
                    RunModel.lease_owner.is_not_distinct_from(run.lease_owner),
                    RunModel.lease_expires_at.is_not_distinct_from(run.lease_expires_at),
                    RunModel.cancellation_requested == 0,
                    expired_or_unowned,
                ).values(status="interrupted", current_stage="interrupted", lease_owner=None, lease_expires_at=None, updated_at=now))
                if result.rowcount != 1:
                    continue
                event = await EventRepository.append_in_transaction(session, RunEventCreate(
                    run_id=run.run_id, event_type="run.interrupted", stage="interrupted",
                    payload={"reason": "startup_recovery", "previous_stage": run.current_stage if run.status == "pausing" else run.status},
                ))
            await self._broadcast(event)
            interrupted.append(run.run_id)
        return interrupted

    async def interrupted_from_replanning(self, run_id: str) -> bool:
        async with self.database.sessions() as session:
            event = await session.scalar(select(RunEventModel).where(
                RunEventModel.run_id == run_id,
                RunEventModel.event_type.in_(("run.interrupted", "plan.replanning", "plan.revised", "plan.created")),
            ).order_by(RunEventModel.event_id.desc()).limit(1))
        return bool(event and (event.event_type == "plan.replanning" or
                               json.loads(event.payload_json or "{}").get("previous_stage") == "replanning"))

    @staticmethod
    def _expired_at(now):
        return or_(RunModel.lease_expires_at.is_(None), RunModel.lease_expires_at <= now)

    async def _broadcast(self, event, override=None) -> None:
        callback = override or self.broadcast_committed
        if callback is not None:
            await callback(event)

    async def _commit_cancel(self, run_id: str, lease_condition, *, require_requested=False, broadcast=None) -> bool:
        async with self.database.transaction() as session:
            event = await self._cancel_in_transaction(session, run_id, lease_condition, require_requested=require_requested)
        if event is None:
            return False
        await self._broadcast(event, broadcast)
        return True

    async def _cancel_in_transaction(self, session, run_id, lease_condition, *, require_requested):
        now = utc_now_iso()
        statement = update(RunModel).where(RunModel.run_id == run_id,
                                           RunModel.status.in_(self.NONTERMINAL_STATUSES), lease_condition)
        if require_requested:
            statement = statement.where(RunModel.cancellation_requested == 1)
        result = await session.execute(statement.values(
            status="cancelled", current_stage="cancelled", cancellation_requested=1,
            lease_owner=None, lease_expires_at=None, completed_at=now, updated_at=now,
            error_code=None, error_message=None,
        ))
        if result.rowcount != 1:
            return None
        run = await session.get(RunModel, run_id)
        config = json.loads(run.config_snapshot_json or "{}")
        config.update(pause_requested=False, resume_requested=False)
        config.pop("pause_resume_status", None)
        run.config_snapshot_json = json_text(config)
        await self._cancelled_checkpoint(session, run, config)
        return await EventRepository.append_in_transaction(session, RunEventCreate(
            run_id=run_id, event_type="run.cancelled", stage="cancelled", payload={"status": "cancelled"},
        ))

    @staticmethod
    async def _cancelled_checkpoint(session, run, config):
        from deepresearch_agent.persistence.models import CheckpointModel
        from .trajectory import CheckpointRepository

        previous = (await session.execute(select(CheckpointModel).where(CheckpointModel.run_id == run.run_id)
                                          .order_by(CheckpointModel.version.desc()).limit(1))).scalar_one_or_none()
        state = json.loads(previous.state_json) if previous is not None and CheckpointRepository.verify(previous) else {}
        if not state:
            trigger = await session.get(MessageModel, run.trigger_message_id)
            state = {
                "run_id": run.run_id, "session_id": run.session_id, "trigger_message_id": run.trigger_message_id,
                "source_mode": run.source_mode, "workflow_mode": run.workflow_mode,
                "original_query": trigger.content if trigger else "",
                "budget_limits": json.loads(run.budget_json or "{}"),
            }
        state.update(status="cancelled", config_snapshot=config, cancellation_requested=True, resume_from_status=None)
        await CheckpointRepository.save_in_transaction(session, run.run_id, "cancelled", state)

    async def _cancel_observed(self, run: RunModel, *, require_requested=False) -> bool:
        if run.lease_owner is None:
            condition = RunModel.lease_owner.is_(None)
        else:
            condition = and_(RunModel.lease_owner == run.lease_owner,
                             RunModel.lease_expires_at.is_not_distinct_from(run.lease_expires_at), self._expired_at(utc_now_iso()))
        return await self._commit_cancel(run.run_id, condition, require_requested=require_requested)

    async def cancel_owned(self, run_id, owner, *, require_requested=False, broadcast=None):
        return await self._commit_cancel(run_id, and_(RunModel.lease_owner == owner, RunModel.lease_expires_at > utc_now_iso()),
                                         require_requested=require_requested, broadcast=broadcast)

    async def cancel_or_request(self, run_id):
        while True:
            run = await self.get(run_id)
            if run is None:
                return "missing"
            if run.status not in self.NONTERMINAL_STATUSES:
                return run.status
            now = utc_now_iso()
            if run.lease_owner is None or run.lease_expires_at is None or run.lease_expires_at <= now:
                if await self._cancel_observed(run):
                    return "cancelled"
                continue
            async with self.database.transaction() as session:
                result = await session.execute(update(RunModel).where(
                    RunModel.run_id == run_id, RunModel.status.in_(self.NONTERMINAL_STATUSES),
                    RunModel.lease_owner == run.lease_owner, RunModel.lease_expires_at > utc_now_iso(),
                ).values(cancellation_requested=1, updated_at=now))
                if result.rowcount == 1:
                    return "requested"

    async def request_cancel(self, run_id: str) -> bool:
        async with self.database.transaction() as session:
            result = await session.execute(update(RunModel).where(RunModel.run_id == run_id, RunModel.status.in_(self.NONTERMINAL_STATUSES)).values(cancellation_requested=1, updated_at=utc_now_iso()))
            return result.rowcount == 1

    async def request_pause(self, run_id: str) -> bool:
        """Request a cooperative pause at the next durable stage boundary."""
        async with self.database.transaction() as session:
            allowed = tuple(status for status in self.ACTIVE_STATUSES if status not in {"pausing", "cancelling"})
            locked = await session.execute(update(RunModel).where(RunModel.run_id == run_id,
                RunModel.status.in_(allowed), RunModel.cancellation_requested == 0).values(updated_at=RunModel.updated_at))
            if locked.rowcount != 1:
                return False
            run = await session.get(RunModel, run_id)
            snapshot = json.loads(run.config_snapshot_json or "{}")
            snapshot["pause_requested"] = True
            run.config_snapshot_json = json_text(snapshot)
            run.status = "pausing"
            run.updated_at = utc_now_iso()
            return True

    async def finalize_pause(self, run_id: str) -> bool:
        """Pause a Run which has no live Runtime task (normally still queued)."""
        async with self.database.transaction() as session:
            run = await session.get(RunModel, run_id)
            if run is None or run.status != "pausing":
                return False
            snapshot = json.loads(run.config_snapshot_json or "{}")
            resume_from = run.current_stage or "queued"
            if resume_from not in self.ACTIVE_STATUSES:
                resume_from = "queued"
            snapshot["pause_resume_status"] = resume_from
            snapshot["pause_requested"] = False
            snapshot["resume_requested"] = False
            run.status = "paused"
            run.current_stage = resume_from
            run.config_snapshot_json = json_text(snapshot)
            run.updated_at = utc_now_iso()
            return True

    async def clear_pause_request(self, run_id: str) -> bool:
        async with self.database.transaction() as session:
            run = await session.get(RunModel, run_id)
            if run is None:
                return False
            snapshot = json.loads(run.config_snapshot_json or "{}")
            snapshot["pause_requested"] = False
            run.config_snapshot_json = json_text(snapshot)
            run.updated_at = utc_now_iso()
            return True

    async def set_pause_resume_status(self, run_id: str, resume_status: str) -> bool:
        """在暂停状态落库前先持久化续跑阶段（崩溃后仍能从安全阶段恢复）。"""
        async with self.database.transaction() as session:
            run = await session.get(RunModel, run_id)
            if run is None:
                return False
            snapshot = json.loads(run.config_snapshot_json or "{}")
            snapshot["pause_resume_status"] = resume_status
            # 暂停即撤销旧的恢复授权，避免下一次重复唤醒信号自动续跑。
            snapshot["resume_requested"] = False
            run.config_snapshot_json = json_text(snapshot)
            run.updated_at = utc_now_iso()
            return True

    async def clear_resume_request(self, run_id: str) -> bool:
        """清除一次性恢复授权（成功从 paused 转入续跑阶段后调用）。"""
        async with self.database.transaction() as session:
            run = await session.get(RunModel, run_id)
            if run is None:
                return False
            snapshot = json.loads(run.config_snapshot_json or "{}")
            snapshot["resume_requested"] = False
            run.config_snapshot_json = json_text(snapshot)
            run.updated_at = utc_now_iso()
            return True

    async def cancel_if_unowned(self, run_id: str) -> bool:
        return await self._commit_cancel(run_id, RunModel.lease_owner.is_(None))

    async def release_lease_and_cancel_paused(self, run_id: str, owner: str, *, broadcast=None) -> bool:
        owner_match = RunModel.lease_owner == owner
        valid = RunModel.lease_expires_at > utc_now_iso()
        async with self.database.transaction() as session:
            # Lock before deciding so a cancel request cannot slip across release.
            await session.execute(update(RunModel).where(RunModel.run_id == run_id, owner_match)
                                  .values(updated_at=RunModel.updated_at))
            event = await self._cancel_in_transaction(session, run_id, and_(
                owner_match, valid, RunModel.status.in_(("paused", "needs_user_input")),
            ), require_requested=True)
            if event is None:
                await session.execute(update(RunModel).where(RunModel.run_id == run_id, owner_match,
                    RunModel.cancellation_requested == 0).values(lease_owner=None, lease_expires_at=None, updated_at=utc_now_iso()))
        if event is None:
            return False
        await self._broadcast(event, broadcast)
        return True

    async def latest_paused_for_session(self, session_id: str) -> Optional[RunModel]:
        """Return the latest Run only when it is paused or waiting to pause."""
        async with self.database.sessions() as session:
            latest = (await session.execute(
                select(RunModel)
                .where(RunModel.session_id == session_id)
                .order_by(RunModel.created_at.desc(), RunModel.run_id.desc())
                .limit(1)
            )).scalar_one_or_none()
            if latest is None:
                return None
            pause_requested = bool(json.loads(latest.config_snapshot_json or "{}").get("pause_requested"))
            return latest if latest.status in {"paused", "pausing"} or pause_requested else None

    async def set_clarification_request(self, run_id: str, request: dict[str, Any]) -> bool:
        """BC-01：兼容旧调用方；Runtime 使用 commit_clarification_wait。"""
        async with self.database.transaction() as session:
            run = await session.get(RunModel, run_id)
            if run is None:
                return False
            snapshot = json.loads(run.config_snapshot_json or "{}")
            snapshot["clarification_request"] = request
            questions = request.get("questions") if isinstance(request, dict) else None
            if isinstance(questions, list) and questions:
                snapshot["clarification_question"] = str(questions[0])
            run.config_snapshot_json = json_text(snapshot)
            run.updated_at = utc_now_iso()
            return True

    async def commit_clarification_wait(
        self, run_id: str, owner: str, proposed, state: dict[str, Any], *, message: str, broadcast=None,
    ) -> tuple[int, dict[str, Any]]:
        """Fence first, then commit the request, waiting status and checkpoint together."""
        from deepresearch_agent.harness.clarifications import prepare_clarification_request
        from .trajectory import CheckpointRepository

        async with self.database.transaction() as session:
            now = utc_now_iso()
            run = await self.fence(session, run_id, owner, state["status"])
            snapshot = json.loads(run.config_snapshot_json or "{}")
            prepare_clarification_request(snapshot, proposed)
            stage = "needs_user_input"
            run.config_snapshot_json = json_text(snapshot)
            run.status = run.current_stage = stage
            run.updated_at = now
            run.error_code = None
            run.error_message = message
            run.usage_json = json_text({"limits": state["budget_limits"], "usage": state["budget_usage"]})
            checkpoint = await CheckpointRepository.save_in_transaction(
                session, run_id, stage, {**state, "status": stage, "config_snapshot": snapshot},
            )
            events = []
            if broadcast is not None:
                events.append(await EventRepository.append_in_transaction(session, RunEventCreate(
                    run_id=run_id, event_type="run.needs_user_input", stage=stage,
                    payload={"status": stage, "error_code": None},
                )))
                if proposed.source == "brief_gate":
                    events.append(await EventRepository.append_in_transaction(session, RunEventCreate(
                        run_id=run_id, event_type="brief_gate.evaluated", stage=stage,
                        payload={"decision": "ask_user", "plan_generation": state["plan_version"]},
                    )))
        for event in events:
            await broadcast(event)
        return checkpoint.version, snapshot

    async def record_clarification_answer(
        self, run_id: str, *,
        message_id: str,
        client_message_id: str,
        content: str,
        clarification_id: str,
        question_id: Optional[str] = None,
    ) -> tuple[str, str]:
        """BC-01：原子记录澄清回答 + 会话消息 + Run 恢复。

        返回 ``(outcome, message_id)``：recorded / duplicate / conflict /
        question_mismatch / not_waiting / missing。同一幂等键重复提交返回
        duplicate 且不再写消息/历史；同键不同内容返回 conflict（API 409）。
        """
        from deepresearch_agent.harness.clarifications import apply_answer, parse_answers

        async with self.database.transaction() as session:
            # Serialize the idempotency check and answer on both dialects.
            await session.execute(update(RunModel).where(RunModel.run_id == run_id).values(updated_at=RunModel.updated_at))
            run = await session.get(RunModel, run_id)
            if run is None:
                return "missing", ""
            snapshot = json.loads(run.config_snapshot_json or "{}")
            existing_answer = next(
                (answer for answer in parse_answers(snapshot) if answer.clarification_id == clarification_id),
                None,
            )
            if existing_answer is not None:
                if existing_answer.content != content:
                    raise AppError(
                        ErrorCode.IDEMPOTENCY_CONFLICT,
                        "client_clarification_id 已被不同的回答内容使用",
                    )
                return "duplicate", existing_answer.message_id or ""
            if run.status != "needs_user_input" or run.cancellation_requested:
                return "not_waiting", ""
            outcome, updated = apply_answer(
                snapshot, clarification_id=clarification_id, content=content,
                message_id=message_id, question_id=question_id, created_at=utc_now_iso(),
            )
            if outcome == "conflict":
                raise AppError(
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    "client_clarification_id 已被不同的回答内容使用",
                )
            if outcome == "question_mismatch":
                return "question_mismatch", ""
            # 消息幂等键与 Run 更新同事务：进程中断不会留下"已恢复但无回答"或
            # 重复消息（client_message_id 在 Session 内唯一）。
            existing_message = (
                await session.execute(select(MessageModel).where(
                    MessageModel.session_id == run.session_id,
                    MessageModel.client_message_id == client_message_id,
                ))
            ).scalar_one_or_none()
            if existing_message is None:
                session.add(MessageModel(
                    message_id=message_id, tenant_id=run.tenant_id,
                    session_id=run.session_id, run_id=run_id,
                    client_message_id=client_message_id, role="user", content=content,
                    metadata_json=json_text({
                        "clarification": True,
                        "clarification_id": clarification_id,
                        "question_id": question_id or (updated.get("clarification_request") or {}).get("question_id"),
                    }),
                    created_at=utc_now_iso(),
                ))
            run.config_snapshot_json = json_text(updated)
            run.status = "queued"
            run.current_stage = "queued"
            run.error_code = None
            run.error_message = None
            run.updated_at = utc_now_iso()
            return "recorded", message_id

    async def resume(self, run_id: str) -> bool:
        async with self.database.transaction() as session:
            await session.execute(update(RunModel).where(RunModel.run_id == run_id).values(updated_at=RunModel.updated_at))
            run = await session.get(RunModel, run_id)
            if run is None or run.cancellation_requested:
                return False
            snapshot = json.loads(run.config_snapshot_json or "{}")
            pending_pause = bool(snapshot.get("pause_requested"))
            if run.status == "needs_user_input":
                return False
            if run.status not in {"interrupted", "paused", "pausing"} and not pending_pause:
                return False
            snapshot["pause_requested"] = False
            # Interrupted Runs keep their marker until Harness loads the latest
            # checkpoint and selects the safe continuation stage.
            if run.status == "paused":
                # 一次性授权：重复的唤醒信号不得把仍处于 paused 的 Run 自动续跑。
                snapshot["resume_requested"] = True
            elif run.status == "pausing":
                # The stage operation is still alive. Cancelling the pending
                # pause lets that same task continue without scheduling a
                # second Runtime or waiting for a checkpoint boundary.
                run.status = run.current_stage or "queued"
            run.error_code = None
            run.error_message = None
            run.config_snapshot_json = json_text(snapshot)
            run.updated_at = utc_now_iso()
            return True

    async def acquire_lease(self, run_id: str, owner: str, *, ttl_seconds: int = 60, expected_stage=None) -> bool:
        now = datetime.now(timezone.utc)
        now_text = now.isoformat().replace("+00:00", "Z")
        expires = (now + timedelta(seconds=ttl_seconds)).isoformat().replace("+00:00", "Z")
        async with self.database.transaction() as session:
            statement = update(RunModel).where(RunModel.run_id == run_id, RunModel.status.in_(self.NONTERMINAL_STATUSES),
                                                RunModel.cancellation_requested == 0)
            if expected_stage is not None:
                statement = statement.where(RunModel.lease_owner == owner, RunModel.lease_expires_at > now_text,
                    or_(RunModel.status == expected_stage, and_(RunModel.status == "pausing", RunModel.current_stage == expected_stage)))
            else:
                statement = statement.where(or_(RunModel.lease_owner.is_(None), self._expired_at(now_text),
                                                RunModel.lease_owner == owner))
            result = await session.execute(statement.values(lease_owner=owner, lease_expires_at=expires, updated_at=now_text))
            return result.rowcount == 1

    async def release_lease(self, run_id: str, owner: str) -> bool:
        async with self.database.transaction() as session:
            result = await session.execute(update(RunModel).where(RunModel.run_id == run_id, RunModel.lease_owner == owner).values(lease_owner=None, lease_expires_at=None, updated_at=utc_now_iso()))
            return result.rowcount == 1


class EventRepository:
    def __init__(self, database: Database):
        self.database = database

    async def append(self, data: RunEventCreate) -> RunEventModel:
        async with self.database.transaction() as session:
            return await self.append_in_transaction(session, data)

    @staticmethod
    async def append_in_transaction(session, data: RunEventCreate) -> RunEventModel:
        safe_payload = sanitize_payload({**data.payload, "schema_version": EVENT_SCHEMA_VERSION})
        model = RunEventModel(run_id=data.run_id, event_type=data.event_type, stage=data.stage, payload_json=json_text(safe_payload), schema_version=EVENT_SCHEMA_VERSION, created_at=utc_now_iso())
        session.add(model)
        await session.flush()
        return model

    async def list_after(self, run_id: str, *, after_event_id: int = 0, limit: int = 500) -> list[RunEventModel]:
        async with self.database.sessions() as session:
            result = await session.execute(select(RunEventModel).where(RunEventModel.run_id == run_id, RunEventModel.event_id > after_event_id).order_by(RunEventModel.event_id).limit(max(1, min(limit, 1000))))
            return list(result.scalars())
