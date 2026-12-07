"""Deterministic admission and durable execution guard for CoreAct plans."""

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import ValidationError

from deepresearch_agent.agents.multi_agent.core.plan_spec import PlanSpec
from .action_models import canonical_sha256
from .clarifications import build_request, clarification_state, store_request
from .contracts import RunStatus, SourceMode
from .errors import AppError, ErrorCode, NeedsUserInput
from .policies import SourcePolicy
from .research_brief import ResearchBrief, UnknownSchemaVersion
from .run_context import RunContext

GATE_VERSION = 1


class ExecutionAdmission(str, Enum):
    PASS = "pass"
    LEGACY_EXEMPT = "legacy_exempt"
    FAIL_MISSING = "fail_missing"
    FAIL_INVALID = "fail_invalid"
    FAIL_CORRUPT = "fail_corrupt"


def requires_gate(driver: Any) -> bool:
    return getattr(driver, "requires_brief_gate", False) is True


def _invalid(message: str) -> AppError:
    return AppError(ErrorCode.CONFIGURATION_INVALID, message)


def planning_schema_error(exc: ValidationError | UnknownSchemaVersion) -> AppError:
    if isinstance(exc, UnknownSchemaVersion):
        return AppError(ErrorCode.UNKNOWN_SCHEMA_VERSION, str(exc))
    return _invalid("Brief Gate：研究需求或计划结构无效")


def read_brief(driver: Any) -> ResearchBrief:
    payload = driver.state.context_snapshot.get("research_brief")
    if not isinstance(payload, dict):
        raise _invalid("Brief Gate：缺少有效的 ResearchBrief")
    return ResearchBrief.from_payload(payload)


def _plan_hash(plan: PlanSpec) -> str:
    payload = plan.model_dump(mode="json", exclude={"plan_id", "status", "created_at", "updated_at"})
    nodes = payload["task_graph"]["nodes"]
    positions = {node["task_id"]: index for index, node in enumerate(nodes)}
    for node in nodes:
        for field in ("task_id", "status", "attempt"):
            del node[field]
        # Edges are semantic; generated task IDs are not.
        node["depends_on"] = sorted(positions[key] for key in node["depends_on"])
    return canonical_sha256(payload)


def _binding(context: RunContext, brief: ResearchBrief, plan: PlanSpec) -> dict[str, Any]:
    config = context.config_snapshot
    return {
        "gate_version": GATE_VERSION,
        "decision": "pass",
        "run_id": context.run_id,
        "brief_id": brief.brief_id,
        "brief_version": brief.version,
        "brief_hash": canonical_sha256(brief.model_dump(mode="json")),
        "plan_generation": context.plan_version,
        "plan_hash": _plan_hash(plan),
        "sources_fingerprint": canonical_sha256({
            "effective_sources": [source.value for source in context.effective_sources],
            "sources": config.get("sources"), "web_apis": config.get("web_apis"),
        }),
        "budget_fingerprint": canonical_sha256(context.budget_limits.model_dump(mode="json")),
        "clarifications_fingerprint": canonical_sha256(clarification_state(config)),
    }


def _candidate(driver: Any) -> PlanSpec:
    plan = getattr(driver.planner_result, "plan_spec", None)
    if not isinstance(plan, PlanSpec):
        raise _invalid("Brief Gate：缺少有效的 PlanSpec")
    # Assignment on existing Pydantic models does not validate at mutation time.
    return PlanSpec.model_validate(plan.model_dump(mode="json"))


def _check_sources(context: RunContext, brief: ResearchBrief, plan: PlanSpec) -> None:
    if plan.source_mode != context.source_mode.value or brief.effective_sources != context.effective_sources:
        raise AppError(ErrorCode.SOURCE_POLICY_VIOLATION, "Brief Gate：研究需求或计划与冻结来源不一致")
    for node in plan.task_graph.nodes:
        validate_action_admission(context, node)


def validate_action_admission(context: RunContext, node) -> None:
    apis = context.config_snapshot.get("web_apis")
    if apis is not None and not isinstance(apis, dict):
        raise _invalid("Brief Gate：web_apis 必须是配置对象")
    if node.parameters.get("side_effect") or node.parameters.get("read_only") is False:
        raise _invalid("Brief Gate：v1 禁止派发有外部副作用的任务")
    try:
        source = SourceMode(node.source_mode)
    except ValueError as exc:
        raise AppError(ErrorCode.SOURCE_POLICY_VIOLATION, "Brief Gate：任务来源无效") from exc
    api = SourcePolicy.TOOL_API.get(node.task_type)
    if (
        source not in context.effective_sources
        or node.task_type not in SourcePolicy.SOURCE_TASK_TYPES[source]
        or (source is SourceMode.WEB and api and apis is not None and apis.get(api) is False)
    ):
        raise AppError(ErrorCode.SOURCE_POLICY_VIOLATION, "Brief Gate：任务来源或工具超出冻结策略")


def evaluate_brief_gate(context: RunContext, driver: Any) -> dict[str, Any]:
    """Evaluate only after Runtime increments the candidate generation."""
    if context.plan_version < 1:
        raise _invalid("Brief Gate：计划代次尚未分配")
    brief, plan = read_brief(driver), _candidate(driver)
    _check_sources(context, brief, plan)
    if not plan.task_graph.nodes:
        raise _invalid("Brief Gate：任务图为空")
    try:
        plan.task_graph.validate_dependencies()
    except ValueError as exc:
        raise _invalid("Brief Gate：任务图有环或包含悬空依赖") from exc
    limits = context.budget_limits
    if limits.max_tool_calls < 1 or len(plan.task_graph.nodes) > limits.max_plan_tasks:
        raise _invalid("Brief Gate：任务数或工具调用预算无效")
    state = clarification_state(context.config_snapshot)
    if state["pending_fingerprint"] is not None:
        raise _invalid("Brief Gate：存在尚未回答的澄清")
    if (
        not (context.resolved_query or context.original_query).strip()
        or not (plan.problem_statement.refined_query or plan.problem_statement.original_query).strip()
        or not brief.goal.strip()
        or any(not question.text.strip() for question in brief.questions)
    ):
        if context.status is not RunStatus.PLANNING:
            raise _invalid("Brief Gate：重规划缺少不可省略的研究输入")
        request = build_request(
            context.config_snapshot, questions=["请明确本次研究的目标或需要回答的核心问题。"],
            source="brief_gate", now=datetime.now(timezone.utc).isoformat(),
        )
        store_request(context.config_snapshot, request)
        raise NeedsUserInput("Brief Gate：缺少明确的研究目标或核心问题")
    if any(not (node.description.strip() or str(node.parameters.get("query") or "").strip()) for node in plan.task_graph.nodes):
        raise _invalid("Brief Gate：任务缺少有效的研究输入")
    return {
        **_binding(context, brief, plan), "assumptions": [],
        "checks": ["brief", "plan", "source_policy", "budget", "clarifications"],
        "issued_at": datetime.now(timezone.utc).isoformat(),
    }


def _legacy_midflight(context: RunContext, driver: Any) -> bool:
    policy = context.config_snapshot.get("brief_gate_policy_version", 0)
    if (
        context.config_snapshot.get("brief_gate_required") is True
        or type(policy) is not int or policy >= GATE_VERSION
        or context.workflow_state.get("orchestration") != "coreact_v1"
        or context.workflow_state.get("legacy_preexecution_checkpoint") is True
        or "brief_gate" in context.workflow_state
        or context.status not in {RunStatus.EXECUTING, RunStatus.RETRYING, RunStatus.REPORTING, RunStatus.VERIFYING}
    ):
        return False
    state = driver.coreact_loop
    if context.plan_version < 1:
        return False
    plan = driver.state.plan
    nodes = {node.task_id: node for node in plan.task_graph.nodes} if isinstance(plan, PlanSpec) else {}
    previous_generation = getattr(plan, "version", None)
    return any(
        record.session_id == context.session_id and record.task_id in nodes and record.tool_calls
        and record.metadata.environment.get("plan_generation", previous_generation) == context.plan_version
        and all(call.tool_call_id.startswith(f"call-{context.run_id}-{record.task_id}-a") for call in record.tool_calls)
        for record in driver.state.execution_records
    ) or bool(state and any(
        item.task.get("task_id") in nodes and (item.plan_generation if item.plan_generation is not None else previous_generation) == context.plan_version
        for item in state.inflight_items()
    )) or bool(state and any(
        settlement.get("plan_generation") == context.plan_version and key in state.committed_action_attempts
        and key.rsplit("#a", 1)[0].removeprefix("action_") in nodes
        for key, settlement in state.attempt_settlements.items()
    ))


def classify_brief_gate_execution_state(context: RunContext, driver: Any) -> ExecutionAdmission:
    if not requires_gate(driver):
        return ExecutionAdmission.PASS
    credential = driver.brief_gate
    if credential is None:
        return ExecutionAdmission.LEGACY_EXEMPT if _legacy_midflight(context, driver) else ExecutionAdmission.FAIL_MISSING
    try:
        if not isinstance(credential, dict) or type(credential.get("gate_version")) is not int:
            return ExecutionAdmission.FAIL_CORRUPT
        if type(credential.get("plan_generation")) is not int or context.plan_version < 1:
            return ExecutionAdmission.FAIL_CORRUPT
        if not isinstance(credential.get("assumptions"), list) or not isinstance(credential.get("checks"), list):
            return ExecutionAdmission.FAIL_CORRUPT
        datetime.fromisoformat(credential["issued_at"])
        expected = _binding(context, read_brief(driver), _candidate(driver))
        if not expected.keys() <= credential.keys():
            return ExecutionAdmission.FAIL_CORRUPT
        if any(credential[key] != value for key, value in expected.items()):
            return ExecutionAdmission.FAIL_INVALID
        return ExecutionAdmission.PASS
    except (AppError, ValueError, TypeError, KeyError, AttributeError):
        return ExecutionAdmission.FAIL_CORRUPT


def guard_execution(context: RunContext, driver: Any) -> None:
    if not requires_gate(driver):
        return
    if driver.orchestration != "coreact_v1":
        raise AppError(ErrorCode.LEGACY_WORKFLOW_UNSUPPORTED, "旧 staged_v1 编排已退役，请人工处理或重建 Run")
    if driver.state.run_id != context.run_id or driver.state.source_mode != context.source_mode.value:
        raise _invalid("Brief Gate：执行状态与 Run 身份或主来源不一致")
    result = classify_brief_gate_execution_state(context, driver)
    if result not in {ExecutionAdmission.PASS, ExecutionAdmission.LEGACY_EXEMPT}:
        raise _invalid(f"Brief Gate：拒绝执行 ({result.value})")


def guard_replanning(context: RunContext, driver: Any) -> None:
    loop = driver.coreact_loop
    raw = context.workflow_state.get("coreact") or {}
    # Include the raw cursor: restoration may filter a malformed pending action,
    # which is not evidence that the external dispatch never happened.
    from deepresearch_agent.harness.coreact_state import attempt_key

    pending = [item.model_dump() for item in loop.inflight_items()] if loop else []
    if not isinstance(raw, dict) or not isinstance(raw.get("pending_batch", []), list):
        raise _invalid("Brief Gate：无法确认在途动作已结算")
    raw_items = list(raw.get("pending_batch", []))
    if raw.get("pending_action") is not None:
        raw_items.append(raw["pending_action"])
    for item in raw_items:
        pending.append(item)
    committed = set(loop.committed_action_attempts if loop else ())
    settlements = loop.attempt_settlements if loop else {}
    from deepresearch_agent.harness.action_models import canonical_sha256
    for item in pending:
        task = item.get("task") if isinstance(item, dict) else None
        attempt = item.get("attempt", 1) if isinstance(item, dict) else None
        key = attempt_key(f"action_{task['task_id']}", attempt) if isinstance(task, dict) and task.get("task_id") else ""
        settlement = settlements.get(key) if isinstance(settlements, dict) else None
        expected_query = canonical_sha256(task.get("parameters", {})) if isinstance(task, dict) else ""
        verdict = settlement.get("verdict") if isinstance(settlement, dict) else None
        valid = (isinstance(task, dict) and task.get("task_id") and type(attempt) is int and key in committed
                 and isinstance(settlement, dict) and settlement.get("run_id") == context.run_id
                 and settlement.get("plan_generation") == context.plan_version
                 and settlement.get("action_id") == f"action_{task['task_id']}"
                 and settlement.get("attempt") == attempt
                 and settlement.get("query_fingerprint") == expected_query
                 and settlement.get("cursor_shrunk") is True
                 and settlement.get("l1") in {"present", "not_applicable"}
                 and settlement.get("l2") in {"present", "not_applicable"}
                 and isinstance(verdict, dict) and verdict.get("task_id") == task["task_id"]
                 and verdict.get("attempt") == attempt and isinstance(verdict.get("passed"), bool))
        if not valid:
            raise _invalid("Brief Gate：可能已派发的动作尚未结算，不能重新规划")
