"""Shared V3 run helpers used by API and CLI entrypoints."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

from app.db.sqlite import SQLiteDB
from app.contracts.trace import TraceEvent
from app.llm.client import LLMProvider
from app.trace.recorder import JsonlTraceRecorder
from app.trace.repository import SQLiteTraceRepository
from app.v3 import build_default_skill_registry
from app.v3.audit.audit_store import AuditLogStore
from app.v3.autonomy.autonomy_runtime import AutonomyRuntime
from app.v3.contracts.agent_message_contracts import AgentMessage, AgentMessageType
from app.v3.contracts.autonomy_contracts import AutonomyPolicy
from app.v3.contracts.event_contracts import EventType, V3Event
from app.v3.contracts.execution_contracts import ExecutionNode, ExecutionReport, TriggerDiagnostic
from app.v3.contracts.graph_contracts import GraphInspection, TaskGraph, TaskNode
from app.v3.contracts.messaging_contracts import MessagePolicy
from app.v3.contracts.planning_contracts import PlanningResult, RecoveryStrategy
from app.v3.contracts.scheduler_contracts import TaskPriority, TaskType
from app.v3.contracts.skill_contracts import SkillInput
from app.v3.contracts.snapshot_contracts import WorkspaceSnapshotMetadata
from app.v3.contracts.trigger_contracts import TriggerRule
from app.v3.events.event_bus import EventBus
from app.v3.events.event_store import EventStore
from app.v3.graph.graph_validator import GraphValidator
from app.v3.governance.circuit_breaker import CircuitBreakerManager
from app.v3.governance.execution_budget import ExecutionBudgetState
from app.v3.governance.propagation_limit import PropagationState
from app.v3.runtime.execution_kernel import ExecutionKernel
from app.v3.runtime.expansion import DynamicExpansion
from app.v3.runtime.graph_executor import GraphExecutor
from app.v3.runtime.messaging import RuntimeMessaging
from app.v3.runtime.skill_executor import SkillExecutor
from app.v3.runtime.snapshot import SnapshotManager
from app.v3.scheduler.scheduler_runtime import SchedulerRuntime
from app.v3.trace import attach_trace_collector, event_to_trace
from app.v3.trigger.trigger_engine import HitCallback, TriggerEngine
from app.v3.trigger.trigger_registry import TriggerRegistry
from app.v3.skills.registry import SkillRegistry


async def run_v3(
    *,
    goal: str | None = None,
    graph: TaskGraph | None = None,
    workdir: str | None = None,
    session_id: str | None = None,
    model: str | None = None,
    provider: LLMProvider | None = None,
    rag_id: str | None = None,
    rag_ids: list[str] | None = None,
    coding_execution_mode: str = "internal",
    external_coding: dict[str, object] | None = None,
    include_events: bool = True,
    include_trace: bool = True,
    registry: SkillRegistry | None = None,
    trigger_rules: list[TriggerRule] | None = None,
    plan_only: bool = False,
    max_triggers_per_run: int = 20,
    max_trigger_depth: int = 5,
    hit_callback: HitCallback | None = None,
    trigger_rule_enabled_overrides: dict[str, bool] | None = None,
    max_steps: int | None = None,
    max_events: int = 200,
    max_runtime_seconds: float | None = None,
    max_autonomy_tasks_per_run: int = 10,
    max_consecutive_rule_hits: int = 5,
    circuit_breaker_threshold: int = 3,
    autonomy_enabled: bool = False,
    autonomy_policies: list[dict[str, Any]] | None = None,
    phase2_features: dict[str, Any] | None = None,
    planning_mode: str = "rule_based",
) -> dict[str, Any]:
    """Run a V3 goal or graph and return serializable output."""
    resolved_workdir = str(Path(workdir or ".").expanduser().resolve())
    event_bus = EventBus()
    event_store = EventStore()
    trace_events = attach_trace_collector(event_bus)
    trigger_execution_nodes: list[ExecutionNode] = []
    trigger_diagnostics: list[TriggerDiagnostic] = []
    agent_messages: list[AgentMessage] = []
    audit_store = AuditLogStore()
    budget = ExecutionBudgetState(
        run_id="",
        max_steps=ExecutionBudgetState.max_steps if max_steps is None else max_steps,
        max_events=max_events,
        max_trigger_count=max_triggers_per_run,
        max_runtime_seconds=ExecutionBudgetState.max_runtime_seconds if max_runtime_seconds is None else max_runtime_seconds,
    )
    propagation = PropagationState(
        run_id="",
        max_depth=max_trigger_depth,
        max_autonomy_tasks_per_run=max_autonomy_tasks_per_run,
        max_consecutive_rule_hits=max_consecutive_rule_hits,
    )
    circuit_breaker = CircuitBreakerManager(
        default_failure_threshold=circuit_breaker_threshold,
    )
    skill_registry = registry or build_default_skill_registry(
        workspace_root=resolved_workdir,
        provider=provider,
        model=model,
        planning_mode=planning_mode,
    )
    skill_executor = SkillExecutor(skill_registry, workspace_root=resolved_workdir)
    graph_executor = GraphExecutor(
        skill_executor,
        event_bus=event_bus,
        event_store=event_store,
        budget=budget,
        audit_store=audit_store,
    )
    kernel = ExecutionKernel(
        graph_executor=graph_executor,
        validator=GraphValidator(skill_registry=skill_registry),
        event_bus=event_bus,
        event_store=event_store,
        budget=budget,
    )

    resolved_graph = graph
    planned_trigger_rules: list[TriggerRule] = []
    planning_result: PlanningResult | None = None
    inspection: GraphInspection | None = None
    if resolved_graph is None:
        if not (goal or "").strip():
            raise ValueError("必须提供 graph 或 goal。")
        planning_result = await plan_v3_graph(
            goal=goal or "",
            workdir=resolved_workdir,
            skill_executor=skill_executor,
            rag_id=rag_id,
            rag_ids=rag_ids,
            coding_execution_mode=coding_execution_mode,
            external_coding=external_coding,
            planning_mode=planning_mode,
            event_bus=event_bus,
        )
        resolved_graph = planning_result.graph
        planned_trigger_rules = list(planning_result.trigger_rules)

    if resolved_graph is None:
        raise ValueError("未能解析可执行的 graph。")
    phase2_config = dict(phase2_features or {})
    expansion_runtime = _build_phase2_expansion(
        graph=resolved_graph,
        phase2_features=phase2_config,
    )
    if expansion_runtime is not None:
        resolved_graph = expansion_runtime.get_expanded_graph()
        if planning_result is not None:
            planning_result = planning_result.model_copy(update={"graph": resolved_graph})
    budget.run_id = resolved_graph.run_id
    propagation.run_id = resolved_graph.run_id
    inspection = build_graph_inspection(resolved_graph, skill_registry=skill_registry)

    effective_trigger_rules = _apply_trigger_rule_enabled_overrides(
        planned_trigger_rules if trigger_rules is None else trigger_rules,
        trigger_rule_enabled_overrides,
    )
    if planning_result is not None:
        recovery_enabled = any(
            rule.enabled and rule.event_type == EventType.TEST_FAILED.value for rule in effective_trigger_rules
        )
        planning_result = planning_result.model_copy(
            update={
                "trigger_rules": list(effective_trigger_rules),
                "recovery_strategy": planning_result.recovery_strategy if recovery_enabled else RecoveryStrategy.NONE,
            }
        )
    if plan_only:
        return {
            "report": None,
            "planning": planning_result,
            "inspection": inspection,
            "events": [],
            "trace": [],
        }

    _attach_trigger_engine(
        event_bus=event_bus,
        event_store=event_store,
        execution_nodes=trigger_execution_nodes,
        diagnostics=trigger_diagnostics,
        messages=agent_messages,
        trigger_rules=effective_trigger_rules,
        skill_executor=skill_executor,
        max_triggers_per_run=max_triggers_per_run,
        max_trigger_depth=max_trigger_depth,
        hit_callback=hit_callback,
        budget=budget,
        propagation=propagation,
        circuit_breaker=circuit_breaker,
        audit_store=audit_store,
    )
    autonomy_runtime: AutonomyRuntime | None = None
    if autonomy_enabled:
        autonomy_runtime = _attach_autonomy_runtime(
            event_bus=event_bus,
            event_store=event_store,
            execution_nodes=trigger_execution_nodes,
            messages=agent_messages,
            skill_executor=skill_executor,
            budget=budget,
            propagation=propagation,
            circuit_breaker=circuit_breaker,
            workspace_root=resolved_workdir,
            audit_store=audit_store,
            policies=_normalize_autonomy_policies(autonomy_policies),
        )

    # 执行状态只属于本次运行，保留调用方和 inspection 中的原始计划。
    resolved_graph = resolved_graph.model_copy(deep=True)
    context = await kernel.run_graph(
        resolved_graph,
        initial_shared_state={
            "workspace_root": resolved_workdir,
            "planning": (
                {
                    **planning_result.model_dump(mode="json", exclude={"graph"}),
                    "execution_layers": inspection.execution_layers if inspection is not None else [],
                }
                if planning_result is not None
                else {}
            ),
        },
        trigger_execution_nodes=trigger_execution_nodes,
        trigger_diagnostics=trigger_diagnostics,
        agent_messages=agent_messages,
    )
    runtime_messaging = _build_runtime_messaging(
        run_id=resolved_graph.run_id,
        phase2_features=phase2_config,
        agent_messages=agent_messages,
    )
    if runtime_messaging is not None:
        for delivered_message in runtime_messaging.to_agent_messages():
            agent_messages.append(delivered_message)
    scheduler_runtime = await _run_scheduler_runtime(
        run_id=resolved_graph.run_id,
        budget=budget,
        phase2_features=phase2_config,
        skill_executor=skill_executor,
        event_bus=event_bus,
        event_store=event_store,
        execution_nodes=trigger_execution_nodes,
        messages=agent_messages,
    )
    report = context.to_report(resolved_graph)
    # 预算耗尽时仍需持久化终态，避免再次发布事件导致触发器执行。
    if not any(item.event_type == EventType.GRAPH_FINISHED.value for item in trace_events):
        trace_events.append(event_to_trace(V3Event(
            run_id=report.run_id,
            event_type=EventType.GRAPH_FINISHED.value,
            source="execution_kernel",
            payload=report.model_dump(mode="json"),
        )))
    snapshot_manager = _capture_phase2_snapshots(
        run_id=resolved_graph.run_id,
        workdir=resolved_workdir,
        phase2_features=phase2_config,
        report=report,
        event_store=event_store,
        trigger_execution_nodes=trigger_execution_nodes,
    )
    for event in trace_events:
        event.session_id = session_id or report.run_id
        event.root_run_id = report.run_id
    _persist_v3_trace(run_id=report.run_id, trace_events=trace_events)
    _persist_v3_run_metadata(
        report=report,
        task=goal or resolved_graph.graph_id,
        workdir=resolved_workdir,
        session_id=session_id or report.run_id,
        model=model or "",
        planning_tokens=planning_result.total_tokens if planning_result else 0,
    )
    return {
        "report": report,
        "planning": planning_result,
        "inspection": inspection,
        "autonomy": (
            {
                "requests": [request.model_dump(mode="json") for request in autonomy_runtime.requests],
                "decisions": [decision.model_dump(mode="json") for decision in autonomy_runtime.decisions],
                "audit_records": [record.model_dump(mode="json") for record in autonomy_runtime.audit_records],
                "decision_traces": [trace.model_dump(mode="json") for trace in autonomy_runtime.decision_traces],
            }
            if autonomy_runtime is not None
            else None
        ),
        "audit": {
            "summary": audit_store.get_audit_summary(report.run_id),
            "records": [record.model_dump(mode="json") for record in audit_store.list_records_by_run_id(report.run_id)],
            "decision_traces": [
                trace.model_dump(mode="json")
                for trace in audit_store.list_decision_traces_by_run_id(report.run_id)
            ],
            "governance_actions": [
                action.model_dump(mode="json")
                for action in audit_store.list_governance_actions_by_run_id(report.run_id)
            ],
            "stop_reasons": [
                reason.model_dump(mode="json")
                for reason in audit_store.list_stop_reasons_by_run_id(report.run_id)
            ],
        },
        "phase2": {
            "expansion": (
                {
                    "requests": [request.model_dump(mode="json") for request in expansion_runtime.requests],
                    "appended_nodes": [node.model_dump(mode="json") for node in expansion_runtime.appended_nodes],
                }
                if expansion_runtime is not None
                else None
            ),
            "messaging": (
                {
                    "messages": [message.model_dump(mode="json") for message in runtime_messaging.messages],
                }
                if runtime_messaging is not None
                else None
            ),
            "scheduler": (
                {
                    "tasks": [task.model_dump(mode="json") for task in scheduler_runtime.tasks],
                }
                if scheduler_runtime is not None
                else None
            ),
            "snapshots": (
                [snapshot.model_dump(mode="json") for snapshot in snapshot_manager.snapshots]
                if snapshot_manager is not None
                else []
            ),
        },
        "events": [event.model_dump(mode="json") for event in event_store.list()] if include_events else [],
        "trace": [event.model_dump(mode="json") for event in trace_events] if include_trace else [],
    }


async def plan_v3_graph(
    *,
    goal: str,
    workdir: str,
    skill_executor: SkillExecutor,
    rag_id: str | None = None,
    rag_ids: list[str] | None = None,
    coding_execution_mode: str = "internal",
    external_coding: dict[str, object] | None = None,
    planning_mode: str = "rule_based",
    event_bus: EventBus | None = None,
) -> PlanningResult:
    """Generate a graph for a V3 goal."""
    run_id = str(uuid4())
    planning_output = await skill_executor.execute(
        "planning",
        SkillInput(
            run_id=run_id,
            payload={
                "goal": goal,
                "workspace_root": workdir,
                "rag_id": rag_id,
                "rag_ids": rag_ids or [],
                "coding_execution_mode": coding_execution_mode,
                "planning_mode": planning_mode,
                **(external_coding or {}),
            },
            context={
                "workspace_root": workdir,
                "event_bus": event_bus,
            },
        ),
    )
    if not planning_output.success:
        raise ValueError(planning_output.error or "planning failed")
    return PlanningResult.model_validate(planning_output.data)


async def inspect_v3_graph(
    *,
    goal: str | None = None,
    graph: TaskGraph | None = None,
    workdir: str | None = None,
    registry: SkillRegistry | None = None,
    rag_id: str | None = None,
    rag_ids: list[str] | None = None,
    coding_execution_mode: str = "internal",
    external_coding: dict[str, object] | None = None,
    provider: LLMProvider | None = None,
    model: str | None = None,
    planning_mode: str = "rule_based",
) -> tuple[GraphInspection, PlanningResult | None]:
    """Inspect a V3 graph or a planner-generated graph without executing it."""
    resolved_workdir = str(Path(workdir or ".").expanduser().resolve())
    skill_registry = registry or build_default_skill_registry(
        workspace_root=resolved_workdir,
        provider=provider,
        model=model,
        planning_mode=planning_mode,
    )
    planning_result: PlanningResult | None = None
    resolved_graph = graph

    if resolved_graph is None:
        if not (goal or "").strip():
            raise ValueError("必须提供 graph 或 goal。")
        planning_result = await plan_v3_graph(
            goal=goal or "",
            workdir=resolved_workdir,
            skill_executor=SkillExecutor(skill_registry),
            rag_id=rag_id,
            rag_ids=rag_ids,
            coding_execution_mode=coding_execution_mode,
            external_coding=external_coding,
            planning_mode=planning_mode,
        )
        resolved_graph = planning_result.graph

    inspection = build_graph_inspection(resolved_graph, skill_registry=skill_registry)
    return inspection, planning_result


def format_v3_result(
    *,
    report: ExecutionReport | None,
    planning: PlanningResult | None = None,
    inspection: GraphInspection | None = None,
    events: list[dict[str, object]] | None = None,
    trace: list[dict[str, object]] | None = None,
) -> str:
    """Format a V3 result for the shared CLI."""
    if report is None:
        lines = ["Answer:", "plan_only=true", "", "Version: v3"]
        if planning is not None:
            lines.extend(
                [
                    f"Graph ID: {planning.graph.graph_id}",
                    f"Goal Kind: {planning.goal_kind}",
                    f"Repo Profile: {planning.repo_profile}",
                    f"Recovery Strategy: {planning.recovery_strategy.value}",
                    f"Coding Mode: {planning.coding_execution_mode}",
                    f"RAG IDs: {planning.rag_ids or ([planning.rag_id] if planning.rag_id else [])}",
                    f"Template: {planning.template_name}",
                ]
            )
        if inspection is not None:
            lines.extend(
                [
                    f"Node Count: {inspection.node_count}",
                    f"Execution Layers: {inspection.execution_layers}",
                ]
            )
        return "\n".join(lines)

    lines = [
        "Answer:",
        report.model_dump_json(indent=2),
        "",
        "Version: v3",
        f"Run ID: {report.run_id}",
        f"Graph ID: {report.graph_id}",
        f"Status: {report.status.value}",
        f"Completed Nodes: {', '.join(report.completed_node_ids) or '-'}",
        f"Failed Nodes: {', '.join(report.failed_node_ids) or '-'}",
        f"Recovered Nodes: {', '.join(report.recovered_node_ids) or '-'}",
        f"Skipped Nodes: {', '.join(report.skipped_node_ids) or '-'}",
    ]
    planning = report.shared_state.get("planning")
    if isinstance(planning, dict):
        lines.extend(
            [
                f"Goal Kind: {planning.get('goal_kind') or '-'}",
                f"Repo Profile: {planning.get('repo_profile') or '-'}",
                f"Recovery Strategy: {planning.get('recovery_strategy') or '-'}",
                f"Coding Mode: {planning.get('coding_execution_mode') or '-'}",
                f"RAG IDs: {planning.get('rag_ids') or ([planning.get('rag_id')] if planning.get('rag_id') else []) or '-'}",
                f"Template: {planning.get('template_name') or '-'}",
                f"Execution Layers: {planning.get('execution_layers') or '-'}",
            ]
        )
    if trace:
        lines.extend(["", "Trace:"])
        lines.extend(f"- {item.get('event_type')}: {item.get('message')}" for item in trace)
    if events:
        lines.extend(["", f"Event Count: {len(events)}"])
    return "\n".join(lines)


def build_graph_inspection(
    graph: TaskGraph,
    *,
    skill_registry: SkillRegistry | None = None,
) -> GraphInspection:
    """Build a validated inspection summary for a graph."""
    GraphValidator(skill_registry=skill_registry).validate(graph)
    node_ids = [node.node_id for node in graph.nodes]
    dependency_map = {node.node_id: list(node.dependencies) for node in graph.nodes}
    dependents_map: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
    for node_id, dependencies in dependency_map.items():
        for dependency in dependencies:
            dependents_map[dependency].append(node_id)

    root_node_ids = [node_id for node_id, dependencies in dependency_map.items() if not dependencies]
    leaf_node_ids = [node_id for node_id, dependents in dependents_map.items() if not dependents]
    execution_layers = _compute_execution_layers(dependency_map)

    return GraphInspection(
        graph=graph,
        is_valid=True,
        node_count=len(graph.nodes),
        edge_count=sum(len(node.dependencies) for node in graph.nodes),
        root_node_ids=root_node_ids,
        leaf_node_ids=leaf_node_ids,
        execution_layers=execution_layers,
    )


def _persist_v3_trace(*, run_id: str, trace_events: list[TraceEvent]) -> None:
    """Persist V3 trace events into the shared trace backends."""
    if not trace_events:
        return
    repository = SQLiteTraceRepository(SQLiteDB())
    recorder = JsonlTraceRecorder(run_id=run_id)
    repository.save_events(run_id, trace_events)
    recorder.record_many(trace_events)


def _persist_v3_run_metadata(
    *,
    report: ExecutionReport,
    task: str,
    workdir: str,
    session_id: str,
    model: str,
    planning_tokens: int = 0,
) -> None:
    """Persist V3 run metadata into the shared runs table for history/detail views."""
    db = SQLiteDB()
    timestamp = db.now()
    db.execute(
        """
        INSERT INTO sessions (id, created_at, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at
        """,
        (session_id, timestamp, timestamp),
    )
    child_tokens = db.fetchone(
        """
        SELECT
            COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
            COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
            COALESCE(SUM(total_tokens), 0) AS total_tokens
        FROM runs
        WHERE parent_run_id = ?
        """,
        (report.run_id,),
    )
    child_prompt = int(child_tokens["prompt_tokens"]) if child_tokens else 0
    child_completion = int(child_tokens["completion_tokens"]) if child_tokens else 0
    child_total = int(child_tokens["total_tokens"]) if child_tokens else 0
    planning = report.shared_state.get("planning") or {}
    total_prompt = int(planning.get("prompt_tokens", 0)) + child_prompt
    total_completion = int(planning.get("completion_tokens", 0)) + child_completion
    total_all = planning_tokens + child_total
    db.execute(
        """
        INSERT INTO runs (
            run_id, session_id, model, task, workdir, is_top_level, parent_run_id, status, step_count, final_output,
            prompt_tokens, completion_tokens, total_tokens, created_at, updated_at, agent_version
        )
        VALUES (?, ?, ?, ?, ?, 1, NULL, ?, ?, ?, ?, ?, ?, ?, ?, 'v3')
        ON CONFLICT(run_id) DO UPDATE SET
            session_id = excluded.session_id,
            model = excluded.model,
            task = excluded.task,
            workdir = excluded.workdir,
            is_top_level = 1,
            parent_run_id = NULL,
            status = excluded.status,
            step_count = excluded.step_count,
            final_output = excluded.final_output,
            prompt_tokens = excluded.prompt_tokens,
            completion_tokens = excluded.completion_tokens,
            total_tokens = excluded.total_tokens,
            agent_version = 'v3',
            updated_at = excluded.updated_at
        """,
        (
            report.run_id,
            session_id,
            model,
            task,
            workdir,
            report.status.value,
            len(report.execution_nodes),
            report.model_dump_json(indent=2),
            total_prompt,
            total_completion,
            total_all,
            timestamp,
            timestamp,
        ),
    )


def _attach_trigger_engine(
    *,
    event_bus: EventBus,
    event_store: EventStore,
    execution_nodes: list[ExecutionNode],
    diagnostics: list[TriggerDiagnostic],
    messages: list[AgentMessage],
    trigger_rules: list[TriggerRule],
    skill_executor: SkillExecutor,
    max_triggers_per_run: int = 20,
    max_trigger_depth: int = 5,
    hit_callback: HitCallback | None = None,
    budget: ExecutionBudgetState | None = None,
    propagation: PropagationState | None = None,
    circuit_breaker: CircuitBreakerManager | None = None,
    audit_store: AuditLogStore | None = None,
) -> None:
    """Attach a trigger engine to the event bus for configured rules."""
    if not trigger_rules:
        return
    trigger_registry = TriggerRegistry()
    for rule in trigger_rules:
        trigger_registry.register(rule)
    trigger_engine = TriggerEngine(
        trigger_registry,
        skill_executor,
        event_bus=event_bus,
        event_store=event_store,
        execution_nodes=execution_nodes,
        diagnostics=diagnostics,
        messages=messages,
        max_triggers_per_run=max_triggers_per_run,
        max_trigger_depth=max_trigger_depth,
        hit_callback=hit_callback,
        budget=budget,
        propagation=propagation,
        circuit_breaker=circuit_breaker,
        audit_store=audit_store,
    )
    for event_type in {rule.event_type for rule in trigger_rules if rule.enabled}:
        event_bus.subscribe(event_type, trigger_engine.handle_event)


def _attach_autonomy_runtime(
    *,
    event_bus: EventBus,
    event_store: EventStore,
    execution_nodes: list[ExecutionNode],
    messages: list[AgentMessage],
    skill_executor: SkillExecutor,
    budget: ExecutionBudgetState | None,
    propagation: PropagationState | None,
    circuit_breaker: CircuitBreakerManager | None,
    workspace_root: str,
    audit_store: AuditLogStore | None,
    policies: list[AutonomyPolicy],
) -> AutonomyRuntime:
    """Attach controlled-autonomy policies to the event bus."""
    autonomy_runtime = AutonomyRuntime(
        skill_executor=skill_executor,
        event_bus=event_bus,
        event_store=event_store,
        execution_nodes=execution_nodes,
        messages=messages,
        budget=budget,
        propagation=propagation,
        circuit_breaker=circuit_breaker,
        audit_store=audit_store,
    )

    policies_by_event: dict[str, list[AutonomyPolicy]] = {}
    for policy in policies:
        policies_by_event.setdefault(policy.event_type, []).append(policy)

    def _make_handler(matched_policies: list[AutonomyPolicy]):
        async def _handle_event(event) -> None:
            event_payload = dict(event.payload)
            changed_files = list(event_payload.get("changed_files", []))
            for policy in matched_policies:
                if policy.require_changed_files and not changed_files:
                    continue
                payload = dict(policy.payload_template)
                payload.setdefault("workspace_root", workspace_root)
                payload.setdefault("workdir", workspace_root)
                if policy.copy_changed_files and changed_files:
                    payload["changed_files"] = changed_files
                request = await autonomy_runtime.create_request_from_policy(
                    policy=policy,
                    run_id=event.run_id,
                    source_event_id=event.event_id,
                    source_trigger_rule_id=event.trigger_rule_id,
                    payload=payload,
                )
                decision = await autonomy_runtime.evaluate_request(request)
                if decision.approved:
                    await autonomy_runtime.execute_approved_request(request, decision)

        return _handle_event

    for event_type, matched_policies in policies_by_event.items():
        event_bus.subscribe(event_type, _make_handler(matched_policies))
    return autonomy_runtime


def _normalize_autonomy_policies(
    autonomy_policies: list[dict[str, Any]] | None,
) -> list[AutonomyPolicy]:
    if autonomy_policies is None:
        return [
            AutonomyPolicy(
                policy_id="default_code_updated_follow_up",
                event_type="code_updated",
                target_skill_name="test_runner",
                reason="code_updated_follow_up_verification",
                copy_changed_files=True,
                require_changed_files=True,
                stop_condition="verification_completed",
            )
        ]
    return [AutonomyPolicy.model_validate(policy) for policy in autonomy_policies]


def _build_phase2_expansion(
    *,
    graph: TaskGraph,
    phase2_features: dict[str, Any],
) -> DynamicExpansion | None:
    config = phase2_features.get("expansion")
    if not config:
        return None
    if config is True:
        config = {"enabled": True}
    if not isinstance(config, dict) or not config.get("enabled", True):
        return None

    expansion = DynamicExpansion(run_id=graph.run_id, original_graph=graph)
    for request_spec in config.get("requests", []):
        request_type = str(request_spec.get("type") or "append_execution_plan")
        reason = str(request_spec.get("reason") or "phase2_expansion")
        if request_type == "append_virtual_node":
            node = TaskNode.model_validate(request_spec["node"])
            request = expansion.request_append_virtual_node(node=node, reason=reason)
        elif request_type == "instantiate_subgraph":
            request = expansion.request_instantiate_subgraph(
                template_id=request_spec.get("template_id"),
                reason=reason,
            )
        else:
            request = expansion.request_append_execution_plan(
                plan=list(request_spec.get("plan", [])),
                reason=reason,
            )
        if request_spec.get("approve", True):
            expansion.approve(request.request_id)
    return expansion


def _build_runtime_messaging(
    *,
    run_id: str,
    phase2_features: dict[str, Any],
    agent_messages: list[AgentMessage],
) -> RuntimeMessaging | None:
    config = phase2_features.get("messaging")
    if not config:
        return None
    if config is True:
        config = {"enabled": True}
    if not isinstance(config, dict) or not config.get("enabled", True):
        return None

    policy = MessagePolicy.model_validate(config.get("policy", {}))
    messaging = RuntimeMessaging(run_id=run_id, policy=policy)
    for message_spec in config.get("messages", []):
        messaging.send(
            from_actor=str(message_spec["from_actor"]),
            to_actor=str(message_spec["to_actor"]),
            message_type=str(message_spec["message_type"]),
            payload=dict(message_spec.get("payload", {})),
            delay_seconds=message_spec.get("delay_seconds"),
            correlation_id=message_spec.get("correlation_id"),
            metadata=dict(message_spec.get("metadata", {})),
        )
    delivered_messages = messaging.tick()
    for delivered in delivered_messages:
        agent_messages.append(
            AgentMessage(
                run_id=run_id,
                from_actor=delivered.from_actor,
                to_actor=delivered.to_actor,
                message_type=AgentMessageType.REQUEST,
                payload=delivered.payload,
                correlation_id=delivered.correlation_id,
            )
        )
    return messaging


async def _run_scheduler_runtime(
    *,
    run_id: str,
    budget: ExecutionBudgetState,
    phase2_features: dict[str, Any],
    skill_executor: SkillExecutor,
    event_bus: EventBus,
    event_store: EventStore,
    execution_nodes: list[ExecutionNode],
    messages: list[AgentMessage],
) -> SchedulerRuntime | None:
    config = phase2_features.get("scheduler")
    if not config:
        return None
    if config is True:
        config = {"enabled": True}
    if not isinstance(config, dict) or not config.get("enabled", True):
        return None

    scheduler = SchedulerRuntime(
        skill_executor=skill_executor,
        budget=budget,
        run_id=run_id,
        event_bus=event_bus,
        event_store=event_store,
        execution_nodes=execution_nodes,
        messages=messages,
    )
    for task_spec in config.get("tasks", []):
        task_type = TaskType(str(task_spec.get("task_type", "delayed")))
        priority = TaskPriority(str(task_spec.get("priority", "normal")))
        common_kwargs = {
            "target_skill_name": str(task_spec["target_skill_name"]),
            "payload": dict(task_spec.get("payload", {})),
            "reason": str(task_spec.get("reason", "")),
            "priority": priority,
            "metadata": dict(task_spec.get("metadata", {})),
        }
        if task_type == TaskType.RECURRING:
            scheduler.schedule_recurring(
                interval_seconds=float(task_spec.get("interval_seconds", 0.0)),
                max_repeats=task_spec.get("max_repeats"),
                **common_kwargs,
            )
        elif task_type == TaskType.INTERVAL:
            scheduler.schedule_interval(
                interval_seconds=float(task_spec.get("interval_seconds", 0.0)),
                max_repeats=task_spec.get("max_repeats"),
                **common_kwargs,
            )
        else:
            scheduler.schedule_delayed(
                delay_seconds=float(task_spec.get("delay_seconds", 0.0)),
                **common_kwargs,
            )

    if config.get("run_loop", False):
        await scheduler.run_loop(
            tick_interval=float(config.get("tick_interval", 0.0)),
            max_ticks=int(config.get("max_ticks", 1)),
        )
    else:
        await scheduler.tick()
    return scheduler


def _capture_phase2_snapshots(
    *,
    run_id: str,
    workdir: str,
    phase2_features: dict[str, Any],
    report: ExecutionReport,
    event_store: EventStore,
    trigger_execution_nodes: list[ExecutionNode],
) -> SnapshotManager | None:
    config = phase2_features.get("snapshot")
    if not config:
        return None
    if config is True:
        config = {"enabled": True}
    if not isinstance(config, dict) or not config.get("enabled", True):
        return None

    snapshot_manager = SnapshotManager(run_id=run_id)
    snapshot_manager.capture_all(
        event_store=event_store,
        completed_nodes=report.completed_node_ids,
        failed_nodes=report.failed_node_ids,
        pending_nodes=report.skipped_node_ids,
        shared_state_keys=sorted(report.shared_state.keys()),
        trigger_count=len(trigger_execution_nodes),
        workspace_metadata=WorkspaceSnapshotMetadata(root_path=workdir),
        label=str(config.get("label", "final")),
        description=str(config.get("description", "post_run_snapshot")),
    )
    return snapshot_manager


def _apply_trigger_rule_enabled_overrides(
    trigger_rules: list[TriggerRule] | None,
    overrides: dict[str, bool] | None,
) -> list[TriggerRule]:
    """Apply external enable/disable overrides without mutating source rules."""
    if not trigger_rules:
        return []
    if not overrides:
        return list(trigger_rules)
    effective_rules: list[TriggerRule] = []
    for rule in trigger_rules:
        override_enabled = overrides.get(rule.rule_id)
        if override_enabled is None:
            effective_rules.append(rule)
            continue
        effective_rules.append(rule.model_copy(update={"enabled": override_enabled}))
    return effective_rules


def _compute_execution_layers(dependency_map: dict[str, list[str]]) -> list[list[str]]:
    remaining = {node_id: set(dependencies) for node_id, dependencies in dependency_map.items()}
    layers: list[list[str]] = []

    while remaining:
        ready = sorted(node_id for node_id, dependencies in remaining.items() if not dependencies)
        if not ready:
            raise ValueError("Graph inspection failed because the graph is not a DAG")
        layers.append(ready)
        for node_id in ready:
            remaining.pop(node_id, None)
        for dependencies in remaining.values():
            dependencies.difference_update(ready)

    return layers
