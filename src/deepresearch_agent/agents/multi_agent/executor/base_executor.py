"""
执行层基础抽象

为不同类型的Worker（检索、研究、反思）提供统一的配置、输入规范与结果包装。
"""
from abc import ABC, abstractmethod
import hashlib
from typing import Dict, Any, Optional
import copy

from pydantic import BaseModel, Field

from deepresearch_agent.agents.multi_agent.core.plan_spec import (
    PlanExecutionSignal,
    TaskNode,
)
from deepresearch_agent.agents.multi_agent.core.state import PlanExecuteState
from deepresearch_agent.agents.multi_agent.core.execution_record import ExecutionRecord
from deepresearch_agent.harness.errors import AppError, ErrorCode


def compact_task_id(run_id: str, plan_generation: int, ordinal: int) -> str:
    """Return the canonical bounded task ID for a run/generation slot."""
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("run_id must be a non-empty string")
    if type(plan_generation) is not int or plan_generation < 1:
        raise ValueError("plan_generation must be a positive integer")
    if type(ordinal) is not int or ordinal < 0:
        raise ValueError("ordinal must be a non-negative integer")
    digest = hashlib.sha256(f"{run_id}:{plan_generation}:{ordinal}".encode("utf-8")).hexdigest()[:8]
    task_id = f"tg{plan_generation}_{digest}"
    if any(len(f"call-{run_id}-{task_id}-a{attempt}") > 64 for attempt in (1, 999)):
        raise ValueError("task ID would exceed the persisted tool-call ID bound")
    return task_id


def wire_plan_generation_ids(plan_specs, run_id: str, plan_generation: int) -> None:
    """Assign deterministic generation IDs to every plan copy and rewrite edges."""
    specs = [spec for spec in plan_specs if spec is not None]
    if not specs:
        return
    first_nodes = list(specs[0].task_graph.nodes)
    old_ids = [node.task_id for node in first_nodes]
    if len(set(old_ids)) != len(old_ids):
        raise AppError(ErrorCode.CONFIGURATION_INVALID, "计划包含重复任务 ID")
    mapping = {old_id: compact_task_id(run_id, plan_generation, ordinal) for ordinal, old_id in enumerate(old_ids)}
    for spec in specs:
        nodes = list(spec.task_graph.nodes)
        if len(nodes) != len(first_nodes):
            raise AppError(ErrorCode.CONFIGURATION_INVALID, "计划副本节点数量不一致")
        for ordinal, node in enumerate(nodes):
            if node.task_id != old_ids[ordinal]:
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "计划副本节点顺序不一致")
            dependencies = list(node.depends_on or [])
            if any(dep not in mapping for dep in dependencies):
                raise AppError(ErrorCode.CONFIGURATION_INVALID, "计划依赖引用未知任务")
            node.task_id = mapping[node.task_id]
            node.depends_on = [mapping[dep] for dep in dependencies]


class ExecutorConfig(BaseModel):
    """
    Worker通用配置
    """

    max_retries: int = Field(default=1, ge=0, description="单个任务的最大重试次数")
    retry_delay_seconds: float = Field(default=0.0, ge=0.0, description="重试之间的延迟")
    enable_reflection: bool = Field(default=False, description="是否启用反思节点")


class TaskExecutionResult(BaseModel):
    """
    任务执行结果包装
    """

    record: ExecutionRecord = Field(description="任务执行记录")
    success: bool = Field(default=True, description="任务是否执行成功")
    error: Optional[str] = Field(default=None, description="失败时的错误信息")


class BaseExecutor(ABC):
    """
    Worker基类

    负责根据PlanExecutionSignal中的任务节点执行具体操作并产出ExecutionRecord。
    """

    worker_type: str = "base_executor"

    def __init__(self, config: Optional[ExecutorConfig] = None) -> None:
        self.config = config or ExecutorConfig()

    @abstractmethod
    def can_handle(self, task_type: str) -> bool:
        """
        判断当前Executor是否能够处理指定类型任务
        """

    @abstractmethod
    def execute_task(
        self,
        task: TaskNode,
        state: PlanExecuteState,
        signal: PlanExecutionSignal,
    ) -> TaskExecutionResult:
        """
        执行单个任务
        """

    def build_default_inputs(self, task: TaskNode) -> Dict[str, Any]:
        """
        构造标准化的工具输入

        默认策略：
            - query: 参数中的query，否则使用任务描述
            - entities: 任务节点中的实体列表
            - parameters: 任务自带参数（深拷贝，避免原数据被修改）
        """
        parameters = copy.deepcopy(task.parameters or {})
        query = parameters.get("query") or task.description
        payload: Dict[str, Any] = {"query": query}

        if task.entities:
            payload.setdefault("entities", task.entities)
            payload.setdefault("start_entities", task.entities)

        # 合并参数，保持参数优先级
        payload.update(parameters)
        return payload
