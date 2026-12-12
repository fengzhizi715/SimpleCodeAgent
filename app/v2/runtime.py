"""V2 Orchestrator Runtime。"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from uuid import uuid4

from app.contracts.message import ChatMessage
from app.contracts.agent import AgentResult, AgentTask, DelegationRecord, SharedWorkspace, TestReport
from app.contracts.planner import Plan, PlanStep
from app.contracts.run import RunChoice, RunMetrics, RunResult, RunUsage
from app.contracts.trace import TraceEvent
from app.core.logger import get_logger
from app.llm.client import LLMProvider
from app.trace.recorder import JsonlTraceRecorder
from app.trace.repository import SQLiteTraceRepository
from app.v1.rag.rag_id_policy import strict_normalize_v2_rag_ids
from app.v1.tools.registry import ToolRegistry
from app.v2.base import AgentContext, OrchestratorDelegationClient
from app.v2.context import ContextBuilder
from app.v2.replay import (
    build_delegation_tree,
    build_execution_log,
    build_execution_nodes,
    build_teaching_view,
)
from app.v2.registry import AgentRegistry
from app.v2.repository import V2Repository
from app.v2.workspace import WorkspaceStore

logger = get_logger(__name__)


class OrchestratorRuntime:
    """中心化多 Agent 主执行循环。"""

    def __init__(
        self,
        *,
        registry: AgentRegistry,
        trace_repository: SQLiteTraceRepository,
        v2_repository: V2Repository | None = None,
        context_builder: ContextBuilder | None = None,
    ) -> None:
        self.registry = registry
        self.trace_repository = trace_repository
        self.v2_repository = v2_repository or V2Repository(trace_repository.db)
        self.context_builder = context_builder or ContextBuilder()

    def _timestamp(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def _make_trace_event(
        self,
        *,
        run_id: str,
        session_id: str,
        event_type: str,
        message: str,
        actor: str | None = None,
        action: str | None = None,
        status: str | None = None,
        input_summary: str | None = None,
        output_summary: str | None = None,
        payload: dict[str, object] | None = None,
        parent_event_id: str | None = None,
    ) -> TraceEvent:
        timestamp = self._timestamp()
        return TraceEvent(
            run_id=run_id,
            root_run_id=run_id,
            session_id=session_id,
            actor=actor,
            action=action,
            status=status,
            input_summary=input_summary,
            output_summary=output_summary,
            started_at=timestamp,
            ended_at=timestamp,
            parent_event_id=parent_event_id,
            event_type=event_type,
            message=message,
            payload=payload or {},
        )

    def run(
        self,
        *,
        provider: LLMProvider,
        model: str,
        task: str,
        session_id: str,
        tool_registry: ToolRegistry,
        workspace_root: str | Path,
        reasoning_mode: str = "default",
        max_steps: int = 8,
        run_timeout_seconds: int = 120,
        max_replans: int = 1,
        enabled_agents: set[str] | list[str] | tuple[str, ...] | None = None,
        review_strategy: dict[str, object] | None = None,
        external_coding: dict[str, object] | None = None,
        use_rag: bool = True,
        rag_id: str | None = None,
        rag_ids: list[str] | None = None,
    ) -> RunResult:
        run_id = str(uuid4())
        trace_recorder = JsonlTraceRecorder(run_id=run_id)
        workspace = SharedWorkspace(session_id=session_id, run_id=run_id, user_goal=task)
        workspace_store = WorkspaceStore(workspace, workspace_root=workspace_root)
        normalized_rag_ids = strict_normalize_v2_rag_ids(rag_id=rag_id, rag_ids=rag_ids) if use_rag else []
        normalized_rag_id = normalized_rag_ids[0] if normalized_rag_ids else ""
        allowed_agents = self._normalize_enabled_agents(enabled_agents)
        orchestrator_policy = self._build_orchestrator_policy(
            enabled_agents=allowed_agents,
            max_steps=max_steps,
            max_replans=max_replans,
            run_timeout_seconds=run_timeout_seconds,
            review_strategy=review_strategy,
            external_coding=external_coding,
        )
        orchestrator_context = self._build_orchestrator_context(policy=orchestrator_policy)
        workspace.private_context["orchestrator"] = orchestrator_context
        workspace.private_context["orchestrator"]["rag_enabled"] = use_rag
        if use_rag:
            workspace.private_context["orchestrator"]["rag_id"] = normalized_rag_id
            workspace.private_context["orchestrator"]["rag_ids"] = normalized_rag_ids
        context = AgentContext(
            provider=provider,
            model=model,
            reasoning_mode=reasoning_mode,
            tool_registry=tool_registry if use_rag else tool_registry.without("retrieve_docs"),
            trace_repository=self.trace_repository,
            trace_recorder=trace_recorder,
            workspace_root=Path(workspace_root).resolve(),
            session_id=session_id,
            run_id=run_id,
        )
        trace_events: list[TraceEvent] = []
        delegation_records: list[DelegationRecord] = []
        delegation_start_event_ids: dict[str, str] = {}
        aggregate_usage = RunUsage()
        aggregate_metrics = RunMetrics()
        # 所有委派（包括自动 review、失败回流和 replan）共用本次运行的策略和统计。
        delegation_client = OrchestratorDelegationClient(
            partial(
                self._call_agent,
                allowed_agents=allowed_agents,
                aggregate_usage=aggregate_usage,
                aggregate_metrics=aggregate_metrics,
            )
        )
        started_at = datetime.now(timezone.utc)
        self.v2_repository.ensure_session(session_id)
        self.v2_repository.ensure_run(
            run_id=run_id,
            session_id=session_id,
            model=model,
            task=task,
            workdir=str(Path(workspace_root).resolve()),
            status="running",
        )
        self.v2_repository.save_workspace(workspace)

        run_started_event = self._make_trace_event(
            run_id=run_id,
            session_id=session_id,
            actor="orchestrator",
            action="run",
            status="started",
            input_summary=task,
            event_type="run_started",
            message="V2 orchestrator run started.",
            payload={
                "model": model,
                "orchestrator_policy": orchestrator_policy,
                "strategy_profile": orchestrator_context.get("strategy_profile", {}),
                "rag_enabled": use_rag,
                "rag_id": normalized_rag_id if use_rag else None,
                "rag_ids": normalized_rag_ids if use_rag else [],
            },
        )
        self._record_trace(trace_events, trace_recorder, run_started_event)

        planner_result = delegation_client.delegate(
            agent_id="planner",
            task=AgentTask(
                session_id=session_id,
                run_id=run_id,
                goal=task,
                step_type="planning",
                target_agent="planner",
                input_data={
                    "rag_enabled": use_rag,
                    **({"rag_id": normalized_rag_id, "rag_ids": normalized_rag_ids} if use_rag else {}),
                },
            ),
            workspace=workspace,
            context=context,
            trace_events=trace_events,
            delegation_records=delegation_records,
            delegation_start_event_ids=delegation_start_event_ids,
            parent_event_id=run_started_event.id,
        )
        if planner_result.status != "completed":
            return self._build_failure_result(
                run_id=run_id,
                session_id=session_id,
                model=model,
                reasoning_mode=reasoning_mode,
                task=task,
                workdir=str(Path(workspace_root).resolve()),
                message=planner_result.error_message or planner_result.summary,
                trace_events=trace_events,
                aggregate_usage=aggregate_usage,
                aggregate_metrics=aggregate_metrics,
                started_at=started_at,
                step_count=0,
                trace_recorder=trace_recorder,
            )

        plan = Plan.model_validate(planner_result.output_data.get("plan", {}))
        plan = self._filter_plan_by_enabled_agents(
            plan=plan,
            enabled_agents=allowed_agents,
            external_coding=orchestrator_policy.get("external_coding"),
        )
        workspace_store.set_plan(plan)
        plan_explanation = self._explain_plan(plan=plan, policy=orchestrator_policy)
        workspace.private_context["orchestrator"]["plan_explanation"] = plan_explanation
        workspace_store.add_artifact(key="plan", artifact_type="plan", summary=plan.summary)
        self.v2_repository.save_workspace(workspace)
        self._record_trace(
            trace_events,
            trace_recorder,
            self._make_trace_event(
                run_id=run_id,
                session_id=session_id,
                actor="orchestrator",
                action="planning",
                status="completed",
                output_summary=plan.summary,
                event_type="workspace_updated",
                message="Initial plan stored in shared workspace.",
                payload={"step_count": len(plan.steps), "plan_explanation": plan_explanation},
                parent_event_id=run_started_event.id,
            ),
        )

        executed_steps = 0
        replan_count = 0
        step_index = 0
        while workspace.current_plan and step_index < len(workspace.current_plan.steps):
            elapsed_seconds = (datetime.now(timezone.utc) - started_at).total_seconds()
            if elapsed_seconds >= run_timeout_seconds:
                return self._build_failure_result(
                    run_id=run_id,
                    session_id=session_id,
                    model=model,
                    reasoning_mode=reasoning_mode,
                    task=task,
                    workdir=str(Path(workspace_root).resolve()),
                    message=f"已达到运行超时时间（{run_timeout_seconds}s），系统已主动停止。",
                    trace_events=trace_events,
                    aggregate_usage=aggregate_usage,
                    aggregate_metrics=aggregate_metrics,
                    started_at=started_at,
                    step_count=executed_steps,
                    trace_recorder=trace_recorder,
                )
            if executed_steps >= max_steps:
                return self._build_failure_result(
                    run_id=run_id,
                    session_id=session_id,
                    model=model,
                    reasoning_mode=reasoning_mode,
                    task=task,
                    workdir=str(Path(workspace_root).resolve()),
                    message="已达到 V2 最大执行步数，系统主动停止以避免无限循环。",
                    trace_events=trace_events,
                    aggregate_usage=aggregate_usage,
                    aggregate_metrics=aggregate_metrics,
                    started_at=started_at,
                    step_count=executed_steps,
                    trace_recorder=trace_recorder,
                )
            step = workspace.current_plan.steps[step_index]
            executed_steps += 1
            step.status = "in_progress"
            step_task = AgentTask(
                session_id=session_id,
                run_id=run_id,
                step_id=step.id,
                goal=step.goal or step.description or step.title,
                step_type=step.type,
                target_agent=self._resolve_step_target_agent(step),
                input_data=self._build_step_input(
                    step,
                    rag_id=normalized_rag_id if use_rag else None,
                    rag_ids=normalized_rag_ids if use_rag else None,
                    rag_enabled=use_rag,
                ),
                success_criteria=list(step.success_criteria),
                retry_count=step.retry_count,
                max_retries=step.max_retries,
            )
            if step_task.target_agent == "reviewer" and review_strategy:
                step_task.input_data["review_strategy"] = review_strategy
            delegation_explanation = self._explain_delegation(
                target_agent=step_task.target_agent,
                task_goal=step_task.goal,
                step_type=step_task.step_type,
                policy=orchestrator_policy,
            )
            step_task.input_data["delegation_explanation"] = delegation_explanation
            result = delegation_client.delegate(
                agent_id=step_task.target_agent,
                task=step_task,
                workspace=workspace,
                context=context,
                trace_events=trace_events,
                delegation_records=delegation_records,
                delegation_start_event_ids=delegation_start_event_ids,
                parent_event_id=run_started_event.id,
            )
            step.status = "completed" if result.status == "completed" else "failed"
            step.output_summary = result.error_message or result.summary
            self._apply_agent_result(
                result=result,
                step_task=step_task,
                workspace_store=workspace_store,
            )
            self.v2_repository.save_workspace(workspace)
            if result.artifacts:
                self.v2_repository.save_artifacts(
                    run_id=run_id,
                    session_id=session_id,
                    artifacts=self._prepare_artifacts(
                        artifacts=result.artifacts,
                        workspace=workspace,
                        producer_agent=step_task.target_agent,
                    ),
                )
            if result.status == "completed":
                if (
                    step_task.target_agent == "coder"
                    and "reviewer" in allowed_agents
                    and self.registry.get("reviewer") is not None
                ):
                    self._run_review_step(
                        workspace=workspace,
                        context=context,
                        delegation_client=delegation_client,
                        trace_events=trace_events,
                        delegation_records=delegation_records,
                        workspace_store=workspace_store,
                        step=step,
                        review_strategy=review_strategy,
                    )
                step_index += 1
                continue
            can_continue = executed_steps < max_steps and (datetime.now(timezone.utc) - started_at).total_seconds() < run_timeout_seconds
            if (
                can_continue
                and step_task.target_agent == "tester"
                and "coder" in allowed_agents
                and result.status == "retryable"
                and step.retry_count < step.max_retries
            ):
                recovered = self._handle_test_failure_feedback(
                    workspace=workspace,
                    context=context,
                    delegation_client=delegation_client,
                    trace_events=trace_events,
                    delegation_records=delegation_records,
                    failed_step=step,
                )
                if recovered:
                    step.retry_count += 1
                    step.status = "pending"
                    self.v2_repository.save_workspace(workspace)
                    continue

            if can_continue and replan_count < max_replans:
                replan_count += 1
                replanned = self._replan(
                    workspace=workspace,
                    context=context,
                    delegation_client=delegation_client,
                    trace_events=trace_events,
                    delegation_records=delegation_records,
                    failed_step=step,
                )
                if replanned:
                    step_index = 0
                    continue
            return self._build_failure_result(
                run_id=run_id,
                session_id=session_id,
                model=model,
                reasoning_mode=reasoning_mode,
                task=task,
                workdir=str(Path(workspace_root).resolve()),
                message=result.error_message or result.summary,
                trace_events=trace_events,
                aggregate_usage=aggregate_usage,
                aggregate_metrics=aggregate_metrics,
                started_at=started_at,
                step_count=executed_steps,
                trace_recorder=trace_recorder,
            )

        final_output = self._compose_final_answer(workspace=workspace, delegation_records=delegation_records)
        incomplete_reason = self._assess_incomplete_reason(
            workspace=workspace,
            delegation_records=delegation_records,
        )
        if incomplete_reason:
            return self._build_failure_result(
                run_id=run_id,
                session_id=session_id,
                model=model,
                reasoning_mode=reasoning_mode,
                task=task,
                workdir=str(Path(workspace_root).resolve()),
                message=f"{final_output}\n\n未完成原因：{incomplete_reason}",
                trace_events=trace_events,
                aggregate_usage=aggregate_usage,
                aggregate_metrics=aggregate_metrics,
                started_at=started_at,
                step_count=executed_steps,
                trace_recorder=trace_recorder,
            )
        finished_event = self._make_trace_event(
            run_id=run_id,
            session_id=session_id,
            actor="orchestrator",
            action="run",
            status="completed",
            output_summary=final_output,
            event_type="run_finished",
            message="V2 orchestrator run finished.",
            payload={"executed_steps": executed_steps, "replan_count": replan_count},
            parent_event_id=run_started_event.id,
        )
        self._record_trace(trace_events, trace_recorder, finished_event)
        self.trace_repository.save_events(run_id, trace_events)
        duration_seconds = max((datetime.now(timezone.utc) - started_at).total_seconds(), 0.0)
        final_result = RunResult(
            id=run_id,
            model=model,
            reasoning_mode=reasoning_mode,
            choices=[RunChoice(index=0, message=ChatMessage(role="assistant", content=final_output))],
            usage=aggregate_usage,
            metrics=aggregate_metrics.model_copy(update={"duration_seconds": duration_seconds}),
            run_id=run_id,
            session_id=session_id,
            step_count=executed_steps,
            status="completed",
            final_output=final_output,
            plan=list(workspace.current_plan.steps) if workspace.current_plan else [],
            trace=trace_events,
        )
        self.v2_repository.save_run(final_result, task, workdir=str(Path(workspace_root).resolve()))
        self.v2_repository.save_workspace(workspace)
        return final_result

    def get_run_replay(self, run_id: str) -> dict[str, object]:
        """返回某次 V2 run 的回放数据。"""
        replay = self.v2_repository.list_run_replay(run_id)
        replay["trace"] = [
            event.model_dump()
            for event in self.trace_repository.query_timeline(run_id)
        ]
        replay["execution_log"] = build_execution_log(
            trace=replay["trace"],
            delegations=replay.get("delegations", []),  # type: ignore[arg-type]
        )
        replay["delegation_tree"] = build_delegation_tree(
            replay.get("delegations", [])  # type: ignore[arg-type]
        )
        replay["execution_nodes"] = build_execution_nodes(
            run=replay.get("run"),  # type: ignore[arg-type]
            workspace=replay.get("workspace"),  # type: ignore[arg-type]
            execution_log=replay["execution_log"],  # type: ignore[arg-type]
            delegation_tree=replay["delegation_tree"],  # type: ignore[arg-type]
            artifacts=replay.get("artifacts", []),  # type: ignore[arg-type]
        )
        replay["teaching_view"] = build_teaching_view(
            run=replay.get("run"),  # type: ignore[arg-type]
            workspace=replay.get("workspace"),  # type: ignore[arg-type]
            execution_log=replay["execution_log"],  # type: ignore[arg-type]
            delegation_tree=replay["delegation_tree"],  # type: ignore[arg-type]
        )
        return replay

    def get_session_replay(self, session_id: str) -> dict[str, object]:
        """返回某个 session 的聚合回放数据。"""
        replay = self.v2_repository.list_session_replay(session_id)
        replay["trace"] = [
            event.model_dump()
            for event in self.trace_repository.query_timeline_by_session(session_id)
        ]
        replay["execution_log"] = build_execution_log(
            trace=replay["trace"],
            delegations=replay.get("delegations", []),  # type: ignore[arg-type]
        )
        replay["delegation_tree"] = build_delegation_tree(
            replay.get("delegations", [])  # type: ignore[arg-type]
        )
        latest_run = replay["runs"][-1] if replay.get("runs") else None  # type: ignore[index]
        latest_workspace = replay["workspaces"][-1] if replay.get("workspaces") else None  # type: ignore[index]
        replay["execution_nodes"] = build_execution_nodes(
            run=latest_run,
            workspace=latest_workspace,
            execution_log=replay["execution_log"],  # type: ignore[arg-type]
            delegation_tree=replay["delegation_tree"],  # type: ignore[arg-type]
            artifacts=replay.get("artifacts", []),  # type: ignore[arg-type]
        )
        replay["teaching_view"] = build_teaching_view(
            run=latest_run,
            workspace=latest_workspace,
            execution_log=replay["execution_log"],  # type: ignore[arg-type]
            delegation_tree=replay["delegation_tree"],  # type: ignore[arg-type]
        )
        return replay

    def list_recent_runs_for_ui(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, object]]:
        """返回最近若干次带 workspace 的 V2 运行摘要。"""
        return self.v2_repository.list_recent_runs_with_workspace(limit=limit, offset=offset)

    def count_runs_for_ui(self) -> int:
        """返回带 workspace 的 V2 运行总数。"""
        return self.v2_repository.count_runs_with_workspace()

    def get_usage_summary_for_ui(self, *, recent_limit: int = 20) -> dict[str, object]:
        """返回 token usage 聚合数据，供 Dashboard 展示。"""
        return self.v2_repository.get_usage_summary_for_ui(recent_limit=recent_limit)

    def delete_run_for_ui(self, run_id: str) -> bool:
        """删除单条 V2 run 及其关联记录。"""
        return self.v2_repository.delete_run_for_ui(run_id)

    def _call_agent(
        self,
        *,
        allowed_agents: set[str],
        aggregate_usage: RunUsage,
        aggregate_metrics: RunMetrics,
        agent_id: str,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        trace_events: list[TraceEvent],
        delegation_records: list[DelegationRecord],
        delegation_start_event_ids: dict[str, str],
        parent_event_id: str | None = None,
    ) -> AgentResult:
        agent = self.registry.get(agent_id)
        delegation_explanation = str(task.input_data.get("delegation_explanation") or "")
        if delegation_explanation:
            orchestrator_context = workspace.private_context.setdefault("orchestrator", {})
            explanations = orchestrator_context.setdefault("delegation_explanations", [])
            if isinstance(explanations, list):
                explanations.append(
                    {
                        "task_id": task.task_id,
                        "step_id": task.step_id,
                        "target_agent": agent_id,
                        "explanation": delegation_explanation,
                    }
                )
        selected_event = self._make_trace_event(
            run_id=context.run_id,
            session_id=context.session_id,
            actor="orchestrator",
            action="agent-select",
            status="completed",
            input_summary=task.goal,
            output_summary=agent_id,
            event_type="agent_selected",
            message=f"Selected agent {agent_id} for delegated step.",
            payload={
                "task_id": task.task_id,
                "step_id": task.step_id,
                "delegation_explanation": delegation_explanation,
            },
            parent_event_id=parent_event_id,
        )
        self._record_trace(trace_events, context.trace_recorder, selected_event)
        delegation = DelegationRecord(
            run_id=context.run_id,
            session_id=context.session_id,
            step_id=task.step_id,
            parent_agent_id="orchestrator",
            target_agent=agent_id,
            task_id=task.task_id,
            status="running",
            summary=task.goal,
        )
        delegation_records.append(delegation)
        self.v2_repository.save_delegation(delegation)
        delegation_started_event = self._make_trace_event(
            run_id=context.run_id,
            session_id=context.session_id,
            actor="orchestrator",
            action="delegation",
            status="started",
            input_summary=task.goal,
            event_type="delegation_started",
            message=f"Delegating step to {agent_id}.",
            payload={
                "task_id": task.task_id,
                "step_id": task.step_id,
                "target_agent": agent_id,
                "delegation_explanation": delegation_explanation,
            },
            parent_event_id=selected_event.id,
        )
        delegation_start_event_ids[task.task_id] = delegation_started_event.id
        self._record_trace(trace_events, context.trace_recorder, delegation_started_event)
        try:
            if agent is None or agent_id not in allowed_agents or agent.spec.availability != "enabled":
                raise ValueError(f"Agent unavailable: {agent_id}")
            prompt_context = self.context_builder.build(agent=agent.spec, task=task, workspace=workspace)
            result = agent.run(task=task, workspace=workspace, context=context, prompt_context=prompt_context)
            self._accumulate_agent_result(
                aggregate_usage=aggregate_usage, aggregate_metrics=aggregate_metrics, result=result,
            )
            if agent_id == "planner" and result.status == "completed":
                plan = Plan.model_validate(result.output_data.get("plan"))
                if not plan.steps:
                    raise ValueError("Planner 未返回可执行步骤。")
            if agent_id == "tester":
                report = TestReport.model_validate(result.output_data.get("test_report"))
                if (result.status == "completed") != (report.status == "passed"):
                    raise ValueError(f"Tester 返回状态 {result.status} 与测试报告 {report.status} 不一致。")
        except Exception as exc:
            logger.exception("Delegation failed: agent=%s run_id=%s", agent_id, context.run_id)
            message = f"{agent_id} 委派失败：{exc}"
            result = AgentResult(
                task_id=task.task_id, agent_id=agent_id, status="failed",
                summary=message, error_message=message,
            )
            if agent_id == "tester":
                result.output_data["test_report"] = TestReport(
                    status="blocked", executed_command=str(task.input_data.get("command") or ""),
                    summary=message, failure_type="delegation_error",
                ).model_dump()
        delegation.status = "completed" if result.status == "completed" else "failed"
        delegation.error_message = result.error_message
        delegation.summary = result.summary
        delegation.finished_at = datetime.now(timezone.utc).isoformat()
        self.v2_repository.save_delegation(delegation)
        self._record_trace(
            trace_events,
            context.trace_recorder,
            self._make_trace_event(
                run_id=context.run_id,
                session_id=context.session_id,
                actor=agent_id,
                action=task.step_type,
                status=result.status,
                input_summary=task.goal,
                output_summary=result.summary,
                event_type="delegation_finished",
                message=f"{agent_id} finished delegated task.",
                payload={"task_id": task.task_id, "step_id": task.step_id, "result_status": result.status},
                parent_event_id=delegation_start_event_ids.get(task.task_id),
            ),
        )
        return result

    def _apply_agent_result(
        self,
        *,
        result: AgentResult,
        step_task: AgentTask,
        workspace_store: WorkspaceStore,
    ) -> None:
        workspace_store.append_note(f"{step_task.target_agent}: {result.summary}")
        workspace_store.upsert_agent_artifacts(result.artifacts)
        if step_task.target_agent == "analyst":
            merged_analysis = workspace_store.merge_analyst_context(result.output_data)
            workspace_store.add_artifact(
                key="project_summary",
                artifact_type="analysis",
                summary="项目分析摘要",
                metadata={
                    "entry_files": merged_analysis.get("entry_files", []),
                    "key_files": merged_analysis.get("key_files", []),
                },
            )
            return
        if step_task.target_agent in {"coder", "external_coder"}:
            changed_files = [
                *[str(path) for path in result.output_data.get("modified_files", [])],
                *[str(path) for path in result.output_data.get("created_files", [])],
                *[str(path) for path in result.output_data.get("deleted_files", [])],
            ]
            if changed_files:
                workspace_store.write_patch_summary(result.summary)
            workspace_store.add_artifact(
                key="patch_summary",
                artifact_type="patch",
                summary=result.summary[:120],
                metadata={
                    "patch_id": result.output_data.get("patch_id"),
                    "base_snapshot_id": result.output_data.get("base_snapshot_id"),
                    "head_snapshot_id": result.output_data.get("head_snapshot_id"),
                    "patch_stats": result.output_data.get("patch_stats", {}),
                    "modified_files": result.output_data.get("modified_files", []),
                    "created_files": result.output_data.get("created_files", []),
                    "deleted_files": result.output_data.get("deleted_files", []),
                    "loop_boundary": result.output_data.get("loop_boundary", {}),
                },
            )
            workspace_store.upsert_private_context("coder", result.output_data)
            return
        if step_task.target_agent == "reviewer":
            workspace_store.add_artifact(
                key="review_report",
                artifact_type="review",
                summary=result.summary[:120],
                metadata={"issue_count": len(result.output_data.get("issues", []))},
            )
            workspace_store.upsert_private_context("reviewer", result.output_data)
            return
        if step_task.target_agent == "tester":
            report = TestReport.model_validate(result.output_data.get("test_report", {}))
            workspace_store.write_test_result(report)
            workspace_store.add_artifact(
                key="latest_test_result",
                artifact_type="test-report",
                summary=report.summary,
                metadata={"executed_command": report.executed_command},
            )
            workspace_store.upsert_private_context("tester", result.output_data)

    def _run_review_step(
        self,
        *,
        workspace: SharedWorkspace,
        context: AgentContext,
        delegation_client: OrchestratorDelegationClient,
        trace_events: list[TraceEvent],
        delegation_records: list[DelegationRecord],
        workspace_store: WorkspaceStore,
        step,
        review_strategy: dict[str, object] | None = None,
    ) -> None:
        review_task = AgentTask(
            session_id=context.session_id,
            run_id=context.run_id,
            step_id=step.id,
            goal="Review 最新代码改动，检查明显风险和可维护性问题。",
            step_type="review",
            target_agent="reviewer",
            input_data={"review_strategy": review_strategy or {}},
            success_criteria=["输出 review 摘要和 issues 列表"],
        )
        review_result = delegation_client.delegate(
            agent_id="reviewer",
            task=review_task,
            workspace=workspace,
            context=context,
            trace_events=trace_events,
            delegation_records=delegation_records,
            delegation_start_event_ids={},
        )
        self._apply_agent_result(
            result=review_result,
            step_task=review_task,
            workspace_store=workspace_store,
        )
        if review_result.artifacts:
            self.v2_repository.save_artifacts(
                run_id=context.run_id,
                session_id=context.session_id,
                artifacts=self._prepare_artifacts(
                    artifacts=review_result.artifacts,
                    workspace=workspace,
                    producer_agent="reviewer",
                ),
            )
        self.v2_repository.save_workspace(workspace)

    def _handle_test_failure_feedback(
        self,
        *,
        workspace: SharedWorkspace,
        context: AgentContext,
        delegation_client: OrchestratorDelegationClient,
        trace_events: list[TraceEvent],
        delegation_records: list[DelegationRecord],
        failed_step: PlanStep,
    ) -> bool:
        test_result = workspace.latest_test_result
        if test_result is None or test_result.status != "failed":
            return False
        # 未收集到任何用例时，Coder 没有可修复的断言/栈，回流只会空转打满步数；交给 RePlan / 新计划处理。
        if test_result.failure_type == "no_tests_collected":
            return False
        for line in test_result.key_logs:
            low = line.lower()
            if "no tests ran" in low or "collected 0 items" in low or "0 tests collected" in low:
                return False
        feedback_task = AgentTask(
            session_id=context.session_id,
            run_id=context.run_id,
            step_id=failed_step.id,
            goal=(
                "根据测试失败结果继续修复当前实现。"
                f" 失败摘要：{test_result.summary}"
            ),
            step_type="coding",
            target_agent="coder",
            input_data={"test_report": test_result.model_dump()},
            success_criteria=["修复当前失败原因，并给出变更摘要"],
            retry_count=failed_step.retry_count,
            max_retries=failed_step.max_retries,
        )
        coder_result = delegation_client.delegate(
            agent_id="coder",
            task=feedback_task,
            workspace=workspace,
            context=context,
            trace_events=trace_events,
            delegation_records=delegation_records,
            delegation_start_event_ids={},
        )
        if coder_result.status != "completed":
            return False
        self._apply_agent_result(
            result=coder_result,
            step_task=feedback_task,
            workspace_store=WorkspaceStore(workspace, workspace_root=context.workspace_root),
        )
        if coder_result.artifacts:
            self.v2_repository.save_artifacts(
                run_id=context.run_id,
                session_id=context.session_id,
                artifacts=self._prepare_artifacts(
                    artifacts=coder_result.artifacts, workspace=workspace, producer_agent="coder",
                ),
            )
        return True

    def _replan(
        self,
        *,
        workspace: SharedWorkspace,
        context: AgentContext,
        delegation_client: OrchestratorDelegationClient,
        trace_events: list[TraceEvent],
        delegation_records: list[DelegationRecord],
        failed_step: PlanStep,
    ) -> bool:
        replan_context = {
            "failed_step_id": failed_step.id,
            "failed_step_title": failed_step.title,
            "failed_agent": failed_step.suggested_agent,
            "failed_step_type": failed_step.type,
            "failure_summary": failed_step.output_summary or "",
            "latest_test_result": (
                workspace.latest_test_result.model_dump()
                if workspace.latest_test_result is not None
                else None
            ),
            "execution_notes": list(workspace.execution_notes[-5:]),
        }
        replan_started_event = self._make_trace_event(
            run_id=context.run_id,
            session_id=context.session_id,
            actor="orchestrator",
            action="replan",
            status="started",
            input_summary=failed_step.output_summary,
            event_type="replan_started",
            message="Replanning after failed step.",
            payload={"failed_step_id": failed_step.id, "replan_context": replan_context},
        )
        self._record_trace(trace_events, context.trace_recorder, replan_started_event)
        orchestrator_context = workspace.private_context["orchestrator"]
        rag_settings = {key: orchestrator_context[key] for key in ("rag_enabled", "rag_id", "rag_ids") if key in orchestrator_context}
        planner_result = delegation_client.delegate(
            agent_id="planner",
            task=AgentTask(
                session_id=context.session_id,
                run_id=context.run_id,
                goal=(
                    f"{workspace.user_goal}\n"
                    f"已失败步骤：{failed_step.title}\n"
                    f"失败信息：{failed_step.output_summary or ''}"
                ),
                step_type="planning",
                target_agent="planner",
                input_data={
                    "replan_context": replan_context,
                    **rag_settings,
                    "delegation_explanation": self._explain_delegation(
                        target_agent="planner",
                        task_goal="根据失败结果重新规划。",
                        step_type="planning",
                        policy=workspace.private_context.get("orchestrator", {}).get("policy", {}),
                    )
                },
            ),
            workspace=workspace,
            context=context,
            trace_events=trace_events,
            delegation_records=delegation_records,
            delegation_start_event_ids={},
            parent_event_id=replan_started_event.id,
        )
        if planner_result.status != "completed":
            self._record_trace(
                trace_events, context.trace_recorder,
                self._make_trace_event(
                    run_id=context.run_id, session_id=context.session_id, actor="orchestrator",
                    action="replan", status="failed", output_summary=planner_result.summary,
                    event_type="replan_finished", message="Replan failed.", parent_event_id=replan_started_event.id,
                ),
            )
            return False
        plan = Plan.model_validate(planner_result.output_data.get("plan", {}))
        policy = orchestrator_context.get("policy", {}) if isinstance(orchestrator_context, dict) else {}
        plan = self._filter_plan_by_enabled_agents(
            plan=plan,
            enabled_agents=self._enabled_agents_from_workspace(workspace),
            external_coding=policy.get("external_coding") if isinstance(policy, dict) else None,
        )
        plan.replan_count = (workspace.current_plan.replan_count if workspace.current_plan else 0) + 1
        workspace.current_plan = plan
        if isinstance(policy, dict):
            workspace.private_context["orchestrator"]["plan_explanation"] = self._explain_plan(plan=plan, policy=policy)
        self.v2_repository.save_workspace(workspace)
        self._record_trace(
            trace_events,
            context.trace_recorder,
            self._make_trace_event(
                run_id=context.run_id,
                session_id=context.session_id,
                actor="orchestrator",
                action="replan",
                status="completed",
                output_summary=plan.summary,
                event_type="replan_finished",
                message="Replan completed.",
                payload={
                    "step_count": len(plan.steps),
                    "plan_explanation": workspace.private_context.get("orchestrator", {}).get("plan_explanation", {}),
                },
                parent_event_id=replan_started_event.id,
            ),
        )
        return True

    def _build_step_input(
        self,
        step,
        *,
        rag_id: str | None = None,
        rag_ids: list[str] | None = None,
        rag_enabled: bool = True,
    ) -> dict[str, object]:
        input_data: dict[str, object] = {}
        input_data["rag_enabled"] = rag_enabled
        step_type = getattr(step, "type", "")
        executor = str(getattr(step, "executor", "internal") or "internal")
        input_data["executor"] = executor
        if step_type == "testing":
            vcmd = getattr(step, "verification_command", None)
            if isinstance(vcmd, str) and vcmd.strip():
                input_data["command"] = vcmd.strip()
        if step_type == "coding" and executor == "external":
            external_agent = getattr(step, "external_agent", None)
            external_command = getattr(step, "external_command", None)
            external_prompt = getattr(step, "external_prompt", None)
            if external_agent:
                input_data["external_agent"] = str(external_agent)
            if external_command:
                input_data["external_command"] = str(external_command)
            if external_prompt:
                input_data["external_prompt"] = str(external_prompt)
        input_data["step_title"] = str(getattr(step, "title", "") or "")
        input_summary = getattr(step, "input_summary", None)
        if input_summary:
            input_data["input_summary"] = input_summary
        tool_name = getattr(step, "tool_name", None)
        if tool_name:
            input_data["tool_name"] = tool_name
        if step_type == "analysis":
            input_data["analysis_mode"] = self._infer_analysis_mode(step)
        if rag_enabled:
            normalized_rag_id = str(rag_id or "").strip()
            if normalized_rag_id:
                input_data["rag_id"] = normalized_rag_id
            if isinstance(rag_ids, list) and rag_ids:
                input_data["rag_ids"] = [str(item).strip() for item in rag_ids if str(item).strip()]
        return input_data

    def _resolve_step_target_agent(self, step) -> str:
        """根据 Step 的 executor 与 suggested_agent 决定实际执行 Agent。"""
        step_type = str(getattr(step, "type", "") or "")
        executor = str(getattr(step, "executor", "internal") or "internal")
        if step_type == "coding" and executor == "external":
            return "external_coder"
        return str(getattr(step, "suggested_agent", None) or "coder")

    def _normalize_enabled_agents(self, enabled_agents: set[str] | list[str] | tuple[str, ...] | None) -> set[str]:
        registered = {spec.agent_id for spec in self.registry.list_available()}
        if enabled_agents is None:
            allowed = set(registered)
        else:
            allowed = {str(agent_id).strip() for agent_id in enabled_agents if str(agent_id).strip()}
            allowed &= registered
        allowed.add("planner")
        allowed.add("orchestrator")
        return allowed

    def _build_orchestrator_policy(
        self,
        *,
        enabled_agents: set[str],
        max_steps: int,
        max_replans: int,
        run_timeout_seconds: int,
        review_strategy: dict[str, object] | None,
        external_coding: dict[str, object] | None,
    ) -> dict[str, object]:
        agent = self.registry.get("orchestrator")
        if agent is not None and hasattr(agent, "build_run_policy"):
            return agent.build_run_policy(  # type: ignore[attr-defined]
                enabled_agents=enabled_agents,
                max_steps=max_steps,
                max_replans=max_replans,
                run_timeout_seconds=run_timeout_seconds,
                review_strategy=review_strategy,
                external_coding=external_coding or {},
            )
        return {
            "orchestrator_agent_id": "orchestrator",
            "mode": "centralized",
            "enabled_agents": sorted(enabled_agents),
            "max_steps": max_steps,
            "max_replans": max_replans,
            "run_timeout_seconds": run_timeout_seconds,
            "delegation_model": "orchestrator_only",
            "sub_agent_delegation_allowed": False,
            "review_strategy": review_strategy or {},
            "external_coding": external_coding or {},
        }

    def _build_orchestrator_context(self, *, policy: dict[str, object]) -> dict[str, object]:
        agent = self.registry.get("orchestrator")
        if agent is not None:
            system_prompt = (
                agent.build_system_prompt(policy=policy)  # type: ignore[attr-defined]
                if hasattr(agent, "build_system_prompt")
                else ""
            )
            strategy_profile = (
                agent.build_strategy_profile(policy=policy)  # type: ignore[attr-defined]
                if hasattr(agent, "build_strategy_profile")
                else {}
            )
        else:
            system_prompt = ""
            strategy_profile = {}
        return {
            "policy": policy,
            "system_prompt": system_prompt,
            "strategy_profile": strategy_profile,
            "delegation_explanations": [],
        }

    def _explain_plan(self, *, plan: Plan, policy: dict[str, object]) -> dict[str, object]:
        agent = self.registry.get("orchestrator")
        if agent is not None and hasattr(agent, "explain_plan"):
            return agent.explain_plan(plan_steps=list(plan.steps), policy=policy)  # type: ignore[attr-defined]
        return {"summary": f"Plan contains {len(plan.steps)} step(s).", "steps": []}

    def _explain_delegation(
        self,
        *,
        target_agent: str,
        task_goal: str,
        step_type: str,
        policy: dict[str, object],
    ) -> str:
        agent = self.registry.get("orchestrator")
        if agent is not None and hasattr(agent, "explain_delegation"):
            return agent.explain_delegation(  # type: ignore[attr-defined]
                target_agent=target_agent,
                task_goal=task_goal,
                step_type=step_type,
                policy=policy,
            )
        return f"Delegating {step_type} step to {target_agent}."

    def _enabled_agents_from_workspace(self, workspace: SharedWorkspace) -> set[str]:
        orchestrator_context = workspace.private_context.get("orchestrator", {})
        if isinstance(orchestrator_context, dict):
            policy = orchestrator_context.get("policy")
            raw = policy.get("enabled_agents") if isinstance(policy, dict) else orchestrator_context.get("enabled_agents")
            if isinstance(raw, list):
                return self._normalize_enabled_agents(raw)
        return self._normalize_enabled_agents(None)

    def _filter_plan_by_enabled_agents(
        self,
        *,
        plan: Plan,
        enabled_agents: set[str],
        external_coding: object | None = None,
    ) -> Plan:
        plan.metadata["enabled_agents"] = sorted(enabled_agents)
        external_policy = external_coding if isinstance(external_coding, dict) else {}
        plan.steps = self._route_disabled_coder_steps_to_external(
            steps=list(plan.steps),
            enabled_agents=enabled_agents,
            external_coding=external_policy,
            plan_metadata=plan.metadata,
        )
        kept_steps: list[PlanStep] = []
        skipped: list[dict[str, object]] = []
        disabled_adjustments: list[str] = []
        disabled_agents: set[str] = set()
        for step in plan.steps:
            target = self._resolve_step_target_agent(step)
            if target != step.suggested_agent:
                step = step.model_copy(update={"suggested_agent": target})
            if target in enabled_agents:
                kept_steps.append(step)
                continue
            disabled_agents.add(target)
            adjustment = self._describe_disabled_agent_adjustment(step=step, enabled_agents=enabled_agents)
            skipped.append(
                {
                    "step_id": step.id,
                    "title": step.title,
                    "disabled_agent": step.suggested_agent,
                    "adjustment": adjustment,
                }
            )
            disabled_adjustments.append(adjustment)
        if disabled_agents:
            for index, step in enumerate(kept_steps):
                update: dict[str, object] = {}
                if "analyst" in disabled_agents and step.suggested_agent == "coder":
                    update["input_requirements"] = [
                        *list(step.input_requirements),
                        "Analyst 已禁用：Coder 需要自行基于可用上下文谨慎定位文件",
                    ]
                    update["disabled_agent_adjustment"] = self._join_adjustment(
                        step.disabled_agent_adjustment,
                        "Analyst 已禁用，编码步骤将不依赖独立项目分析产物。",
                    )
                if "tester" in disabled_agents and step.suggested_agent == "coder":
                    update["success_criteria"] = [
                        *list(step.success_criteria),
                        "Tester 已禁用：最终答复必须说明未执行自动测试",
                    ]
                    update["disabled_agent_adjustment"] = self._join_adjustment(
                        str(update.get("disabled_agent_adjustment") or step.disabled_agent_adjustment or ""),
                        "Tester 已禁用，计划目标从“验证通过”调整为“完成修改并明确未验证风险”。",
                    )
                if "reviewer" in disabled_agents and step.suggested_agent == "coder":
                    update["disabled_agent_adjustment"] = self._join_adjustment(
                        str(update.get("disabled_agent_adjustment") or step.disabled_agent_adjustment or ""),
                        "Reviewer 已禁用，本次运行不会执行独立 review gate。",
                    )
                if update:
                    kept_steps[index] = step.model_copy(update=update)
        if skipped:
            plan.metadata["skipped_disabled_agents"] = skipped
            plan.metadata["disabled_agent_adjustments"] = disabled_adjustments
        plan.steps = kept_steps
        return plan

    def _route_disabled_coder_steps_to_external(
        self,
        *,
        steps: list[PlanStep],
        enabled_agents: set[str],
        external_coding: dict[str, object],
        plan_metadata: dict[str, object],
    ) -> list[PlanStep]:
        """当内置 Coder 禁用但 ExternalCoder 可用时，把 coding step 改路由而不是丢弃。"""
        if "coder" in enabled_agents or "external_coder" not in enabled_agents:
            return steps
        if not bool(external_coding.get("enabled", False)):
            return steps

        preferred_agent = str(external_coding.get("preferred_agent") or "codex_cli").strip() or "codex_cli"
        rerouted: list[dict[str, object]] = []
        updated_steps: list[PlanStep] = []
        for step in steps:
            if step.type == "coding" and (step.suggested_agent or "coder") == "coder":
                adjustment = (
                    "内置 Coder 被本次运行配置禁用；该编码步骤已路由给 ExternalCoder，"
                    f"由 {preferred_agent} 外部 CLI 执行。"
                )
                updated_step = step.model_copy(
                    update={
                        "suggested_agent": "external_coder",
                        "executor": "external",
                        "external_agent": step.external_agent or preferred_agent,
                        "external_prompt": step.external_prompt or step.goal or step.description or step.title,
                        "disabled_agent_adjustment": self._join_adjustment(
                            step.disabled_agent_adjustment,
                            adjustment,
                        ),
                    }
                )
                updated_steps.append(updated_step)
                rerouted.append(
                    {
                        "step_id": step.id,
                        "title": step.title,
                        "from_agent": "coder",
                        "to_agent": "external_coder",
                        "external_agent": preferred_agent,
                        "reason": adjustment,
                    }
                )
                continue
            updated_steps.append(step)

        if rerouted:
            existing = plan_metadata.get("rerouted_external_coding_steps")
            existing_items = existing if isinstance(existing, list) else []
            plan_metadata["rerouted_external_coding_steps"] = [*existing_items, *rerouted]
        return updated_steps

    def _describe_disabled_agent_adjustment(self, *, step: PlanStep, enabled_agents: set[str]) -> str:
        agent = step.suggested_agent or "unknown"
        if agent == "tester":
            return "Tester 被本次运行配置禁用，验证步骤已移除；最终结果只能表述为未自动验证。"
        if agent == "reviewer":
            return "Reviewer 被本次运行配置禁用，review gate 已移除；由最终答复提示人工复核风险。"
        if agent == "analyst":
            return "Analyst 被本次运行配置禁用，分析步骤已移除；后续步骤需依赖已有上下文。"
        if agent == "coder":
            return "Coder 被本次运行配置禁用，编码步骤已移除；计划无法产生代码改动。"
        return f"{agent} 被禁用，步骤已过滤。当前启用 Agent：{', '.join(sorted(enabled_agents))}。"

    def _join_adjustment(self, existing: str | None, addition: str) -> str:
        existing_clean = str(existing or "").strip()
        if not existing_clean:
            return addition
        if addition in existing_clean:
            return existing_clean
        return f"{existing_clean} {addition}"

    def _infer_analysis_mode(self, step) -> str:
        title = str(getattr(step, "title", "") or "").lower()
        goal = str(getattr(step, "goal", "") or "").lower()
        tool_name = str(getattr(step, "tool_name", "") or "").lower()
        haystack = " ".join(part for part in [title, goal, tool_name] if part)
        if any(token in haystack for token in ("总结", "汇总", "概述", "summary", "summar", "final")):
            return "summary"
        if any(token in haystack for token in ("read_file", "读取", "关键文件", "配置文件", "入口文件")):
            return "key_file_read"
        return "directory_scan"

    def _compose_final_answer(
        self,
        *,
        workspace: SharedWorkspace,
        delegation_records: list[DelegationRecord],
    ) -> str:
        lines = [f"目标：{workspace.user_goal}"]
        analyst_context = workspace.private_context.get("analyst", {})
        project_summary = str(analyst_context.get("project_summary") or workspace.project_summary).strip()
        if project_summary:
            lines.append(f"项目分析：{project_summary}")
        module_responsibilities = analyst_context.get("module_responsibilities", {})
        if isinstance(module_responsibilities, dict) and module_responsibilities:
            pairs = [
                f"{str(name)}: {str(summary)}"
                for name, summary in list(module_responsibilities.items())[:6]
                if str(name).strip() and str(summary).strip()
            ]
            if pairs:
                lines.append(f"模块职责：{'；'.join(pairs)}")
        if analyst_context.get("entry_files"):
            lines.append(f"关键入口：{', '.join(str(item) for item in analyst_context['entry_files'][:5])}")
        key_files = analyst_context.get("key_files", [])
        if isinstance(key_files, list) and key_files:
            key_file_labels: list[str] = []
            for item in key_files[:5]:
                if isinstance(item, dict) and item.get("path"):
                    label = str(item["path"])
                    reason = str(item.get("reason") or "").strip()
                    key_file_labels.append(f"{label}({reason})" if reason else label)
                elif isinstance(item, str):
                    key_file_labels.append(item)
            if key_file_labels:
                lines.append(f"关键文件：{', '.join(key_file_labels)}")
        coding_hints = analyst_context.get("coding_hints", [])
        if isinstance(coding_hints, list) and coding_hints:
            lines.append(f"开发提示：{'；'.join(str(item) for item in coding_hints[:3])}")
        if workspace.latest_patch_summary:
            lines.append(f"代码改动：{workspace.latest_patch_summary}")
        coder_context = workspace.private_context.get("coder", {})
        if not workspace.latest_patch_summary and isinstance(coder_context, dict):
            coder_summary = str(
                coder_context.get("final_output") or coder_context.get("summary") or ""
            ).strip()
            if coder_summary:
                lines.append(f"最终产出：{coder_summary}")
        changed_files = [
            *[str(path) for path in coder_context.get("modified_files", [])],
            *[str(path) for path in coder_context.get("created_files", [])],
        ]
        if changed_files:
            lines.append(f"涉及文件：{', '.join(changed_files[:8])}")
        risk_notes = [str(note) for note in coder_context.get("risk_notes", []) if str(note).strip()]
        if risk_notes:
            lines.append(f"风险提示：{'；'.join(risk_notes[:3])}")
        reviewer_context = workspace.private_context.get("reviewer", {})
        review_issues = reviewer_context.get("issues", []) if isinstance(reviewer_context, dict) else []
        if isinstance(review_issues, list) and review_issues:
            lines.append(f"Review 发现问题数：{len(review_issues)}")
        if workspace.latest_test_result is not None:
            lines.append(
                f"测试结果：{workspace.latest_test_result.status}，"
                f"{workspace.latest_test_result.summary}"
            )
            lines.append(f"验证命令：{workspace.latest_test_result.executed_command}")
        if delegation_records:
            lines.append(f"共执行 {len(delegation_records)} 次委派。")
        return "\n".join(lines)

    def _assess_incomplete_reason(
        self,
        *,
        workspace: SharedWorkspace,
        delegation_records: list[DelegationRecord],
    ) -> str | None:
        if workspace.current_plan is None or not workspace.current_plan.steps:
            return "当前启用的 Agent 无法执行计划中的任何步骤。"
        if workspace.latest_test_result is not None and workspace.latest_test_result.status != "passed":
            return (
                "最后一次验证未通过，不能将本次运行标记为完成。"
                f" 验证命令：{workspace.latest_test_result.executed_command}。"
                f" 结果：{workspace.latest_test_result.summary}"
            )

        if not self._looks_like_code_change_goal(workspace.user_goal):
            return None

        coder_context = workspace.private_context.get("coder", {})
        changed_files: list[str] = []
        if isinstance(coder_context, dict):
            for key in ("modified_files", "created_files", "deleted_files"):
                values = coder_context.get(key, [])
                if isinstance(values, list):
                    changed_files.extend(str(value) for value in values if str(value).strip())
        has_completed_coder = any(
            record.target_agent == "coder" and record.status == "completed"
            for record in delegation_records
        )
        if not workspace.latest_patch_summary and not changed_files and not has_completed_coder:
            return "用户目标属于代码修改/修复类任务，但本次运行没有产生 Coder 改动或补丁摘要。"
        return None

    def _looks_like_code_change_goal(self, goal: str) -> bool:
        normalized = goal.lower()
        change_keywords = (
            "修复",
            "bug",
            "实现",
            "增加",
            "新增",
            "修改",
            "改动",
            "优化",
            "fix",
            "bugfix",
            "implement",
            "add ",
            "change",
            "update",
            "refactor",
        )
        return any(keyword in normalized for keyword in change_keywords)

    def _accumulate_agent_result(
        self,
        *,
        aggregate_usage: RunUsage,
        aggregate_metrics: RunMetrics,
        result: AgentResult,
    ) -> None:
        if result.usage is not None:
            aggregate_usage.prompt_tokens += result.usage.prompt_tokens
            aggregate_usage.completion_tokens += result.usage.completion_tokens
            aggregate_usage.total_tokens += result.usage.total_tokens
        if result.metrics is not None:
            aggregate_metrics.llm_call_count += result.metrics.llm_call_count
            aggregate_metrics.tool_call_count += result.metrics.tool_call_count
            aggregate_metrics.tool_error_count += result.metrics.tool_error_count
            aggregate_metrics.memory_write_count += result.metrics.memory_write_count
            aggregate_metrics.fallback_count += result.metrics.fallback_count

    def _build_failure_result(
        self,
        *,
        run_id: str,
        session_id: str,
        model: str,
        reasoning_mode: str,
        task: str,
        workdir: str | None,
        message: str,
        trace_events: list[TraceEvent],
        aggregate_usage: RunUsage,
        aggregate_metrics: RunMetrics,
        started_at: datetime,
        step_count: int,
        trace_recorder: JsonlTraceRecorder,
    ) -> RunResult:
        failure_event = self._make_trace_event(
            run_id=run_id,
            session_id=session_id,
            actor="orchestrator",
            action="run",
            status="failed",
            output_summary=message,
            event_type="run_failed",
            message="V2 orchestrator run failed.",
        )
        self._record_trace(trace_events, trace_recorder, failure_event)
        self.trace_repository.save_events(run_id, trace_events)
        duration_seconds = max((datetime.now(timezone.utc) - started_at).total_seconds(), 0.0)
        failed_result = RunResult(
            id=run_id,
            model=model,
            reasoning_mode=reasoning_mode,
            choices=[RunChoice(index=0, message=ChatMessage(role="assistant", content=message))],
            usage=aggregate_usage,
            metrics=aggregate_metrics.model_copy(update={"duration_seconds": duration_seconds}),
            run_id=run_id,
            session_id=session_id,
            step_count=step_count,
            status="failed",
            final_output=message,
            trace=trace_events,
        )
        self.v2_repository.save_run(
            failed_result,
            task,
            workdir=workdir,
        )
        return failed_result

    def _prepare_artifacts(
        self,
        *,
        artifacts: list,
        workspace: SharedWorkspace,
        producer_agent: str,
    ) -> list:
        version_by_key = {
            item.key: item.version
            for item in workspace.artifacts_index
        }
        prepared = []
        for artifact in artifacts:
            current_version = version_by_key.get(artifact.key, 1)
            prepared.append(
                artifact.model_copy(
                    update={
                        "version": artifact.version if artifact.version > 1 else current_version,
                        "producer_agent": artifact.producer_agent or producer_agent,
                    }
                )
            )
        return prepared

    def _record_trace(
        self,
        trace_events: list[TraceEvent],
        trace_recorder: JsonlTraceRecorder,
        event: TraceEvent,
    ) -> None:
        trace_events.append(event)
        trace_recorder.record(event)
