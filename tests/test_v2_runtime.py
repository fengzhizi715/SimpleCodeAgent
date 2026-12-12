"""V2 Orchestrator Runtime tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.contracts.agent import AgentResult, AgentSpec, AgentTask, SharedWorkspace, TestReport
from app.core.exceptions import RagIdValidationError
from app.contracts.planner import Plan, PlanStep
from app.contracts.run import RunMetrics, RunRequest, RunResult, RunUsage
from app.db.sqlite import SQLiteDB
from app.llm.client import LLMProvider
from app.trace.repository import SQLiteTraceRepository
from app.v1.tools.registry import ToolRegistry
from app.v2.base import AgentBase, AgentContext
from app.v2.agents import OrchestratorAgent
from app.v2.registry import AgentRegistry
from app.v2.runtime import OrchestratorRuntime


class DummyProvider(LLMProvider):
    """测试中的占位 Provider。"""

    def chat(self, chat_request: RunRequest) -> RunResult:  # pragma: no cover - should not be called
        raise AssertionError("DummyProvider.chat should not be called in this test.")


class FakePlannerAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="planner",
                role="planner",
                description="fake planner",
                capabilities=["plan"],
            )
        )

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        plan = Plan(
            summary="fake plan",
            steps=[
                PlanStep(
                    title="分析项目",
                    goal="分析项目",
                    type="analysis",
                    suggested_agent="analyst",
                    success_criteria=["产出项目摘要"],
                ),
                PlanStep(
                    title="修改代码",
                    goal="修改代码",
                    type="coding",
                    suggested_agent="coder",
                    success_criteria=["产出改动摘要"],
                ),
                PlanStep(
                    title="运行测试",
                    goal="运行测试",
                    type="testing",
                    suggested_agent="tester",
                    success_criteria=["测试通过"],
                ),
            ],
        )
        return AgentResult(
            task_id=task.task_id,
            agent_id="planner",
            status="completed",
            summary="planned",
            output_data={"plan": plan.model_dump()},
        )


class FakeAnalystAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="analyst",
                role="analyst",
                description="fake analyst",
                capabilities=["analysis"],
            )
        )

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        return AgentResult(
            task_id=task.task_id,
            agent_id="analyst",
            status="completed",
            summary="分析完成",
            usage=RunUsage(prompt_tokens=11, completion_tokens=7, total_tokens=18),
            metrics=RunMetrics(llm_call_count=1, tool_call_count=3),
            output_data={
                "project_summary": "这是一个带 v1/v2 目录的示例工程。",
                "module_responsibilities": {"app": "主体代码目录。", "tests": "测试目录。"},
                "entry_files": ["app/main.py", "app/api/routes/agent.py"],
                "key_files": [{"path": "app/main.py", "reason": "应用入口"}],
                "coding_hints": ["优先从 app 和 tests 理解结构。"],
            },
        )


class MergingAnalystAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="analyst",
                role="analyst",
                description="merging analyst",
                capabilities=["analysis"],
            )
        )
        self.call_count = 0

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        self.call_count += 1
        if self.call_count == 1:
            return AgentResult(
                task_id=task.task_id,
                agent_id="analyst",
                status="completed",
                summary="完成目录扫描",
                output_data={
                    "project_summary": "这是一个 Gradle Kotlin 项目。",
                    "module_responsibilities": {"src": "应用源码目录。"},
                    "entry_files": ["build.gradle.kts"],
                    "key_files": [{"path": "build.gradle.kts", "reason": "构建入口"}],
                    "coding_hints": ["先理解构建脚本。"],
                    "analysis_mode": "directory_scan",
                },
            )
        return AgentResult(
            task_id=task.task_id,
            agent_id="analyst",
            status="completed",
            summary="完成关键文件总结",
                output_data={
                    "project_summary": "总结阶段补充了模块边界。",
                    "module_responsibilities": {"domain": "领域模型目录。"},
                    "entry_files": [str((context.workspace_root / "settings.gradle.kts").resolve())],
                    "key_files": [{"path": str((context.workspace_root / "settings.gradle.kts").resolve()), "reason": "模块装配入口"}],
                    "coding_hints": ["确认 src 与 domain 的边界。"],
                    "analysis_mode": "summary",
                },
            )


class FakeCoderAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="coder",
                role="coder",
                description="fake coder",
                capabilities=["coding"],
            )
        )

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        return AgentResult(
            task_id=task.task_id,
            agent_id="coder",
            status="completed",
            summary="已修改 app/v2 相关代码。",
            usage=RunUsage(prompt_tokens=20, completion_tokens=9, total_tokens=29),
            metrics=RunMetrics(llm_call_count=1, tool_call_count=2),
            output_data={"final_output": "patched", "modified_files": ["app/v2/runtime.py"]},
        )


class FailingFakeCoderAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="coder",
                role="coder",
                description="failing fake coder",
                capabilities=["coding"],
            )
        )

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        return AgentResult(
            task_id=task.task_id,
            agent_id="coder",
            status="failed",
            summary="编码失败",
            error_message="无法生成可靠改动",
        )


class AnswerOnlyCoderAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="coder",
                role="coder",
                description="answer only coder",
                capabilities=["answer-generation"],
            )
        )

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        return AgentResult(
            task_id=task.task_id,
            agent_id="coder",
            status="completed",
            summary="基于知识库给出 OpenCV 直方图匹配算法。",
            output_data={
                "summary": "基于知识库给出 OpenCV 直方图匹配算法。",
                "final_output": "完整算法：计算源图和参考图 CDF，构造 LUT，再用 cv::LUT 映射。",
                "modified_files": [],
                "created_files": [],
                "deleted_files": [],
            },
        )


class TwoStepPlannerAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="planner",
                role="planner",
                description="two-step planner",
                capabilities=["plan"],
            )
        )

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        plan = Plan(
            summary="two-step plan",
            steps=[
                PlanStep(
                    title="分析",
                    goal="先分析",
                    type="analysis",
                    suggested_agent="analyst",
                    success_criteria=["有摘要"],
                ),
                PlanStep(
                    title="编码",
                    goal="再编码",
                    type="coding",
                    suggested_agent="coder",
                    success_criteria=["有改动"],
                ),
            ],
        )
        return AgentResult(
            task_id=task.task_id,
            agent_id="planner",
            status="completed",
            summary="planned",
            output_data={"plan": plan.model_dump()},
        )


class FakeTesterAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="tester",
                role="tester",
                description="fake tester",
                capabilities=["testing"],
            )
        )

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        report = TestReport(
            status="passed",
            executed_command="pytest -q",
            summary="测试通过。",
        )
        return AgentResult(
            task_id=task.task_id,
            agent_id="tester",
            status="completed",
            summary="测试通过。",
            metrics=RunMetrics(tool_call_count=1),
            output_data={"test_report": report.model_dump()},
        )


class FailingNoTestsTesterAgent(AgentBase):
    def __init__(self) -> None:
        super().__init__(
            AgentSpec(
                agent_id="tester",
                role="tester",
                description="failing tester",
                capabilities=["testing"],
            )
        )

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        report = TestReport(
            status="failed",
            executed_command="pytest -q",
            summary="未收集到测试用例。",
            failure_type="no_tests_collected",
            key_logs=["no tests ran in 0.00s"],
        )
        return AgentResult(
            task_id=task.task_id,
            agent_id="tester",
            status="failed",
            summary=report.summary,
            output_data={"test_report": report.model_dump()},
        )


def test_v2_runtime_orchestrates_agents_and_updates_workspace(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()
    registry.register(OrchestratorAgent())
    registry.register(FakePlannerAgent())
    registry.register(FakeAnalystAgent())
    registry.register(FakeCoderAgent())
    registry.register(FakeTesterAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    result = runtime.run(
        provider=DummyProvider(),
        model="dummy-model",
        task="为 v2 落一个多智能体骨架",
        session_id="test-session",
        tool_registry=ToolRegistry(workspace_root=tmp_path),
        workspace_root=tmp_path,
        max_steps=6,
    )

    assert result.status == "completed"
    assert result.step_count == 3
    assert "项目分析：这是一个带 v1/v2 目录的示例工程。" in result.final_output
    assert "模块职责：app: 主体代码目录。；tests: 测试目录。" in result.final_output
    assert "关键文件：app/main.py(应用入口)" in result.final_output
    assert "开发提示：优先从 app 和 tests 理解结构。" in result.final_output
    assert "代码改动：已修改 app/v2 相关代码。" in result.final_output
    assert "测试结果：passed，测试通过。" in result.final_output
    assert result.usage is not None
    assert result.usage.total_tokens == 47
    assert result.metrics is not None
    assert result.metrics.llm_call_count == 2
    assert result.metrics.tool_call_count == 6
    assert any(event.event_type == "delegation_started" for event in result.trace)
    assert any(event.event_type == "agent_selected" for event in result.trace)
    run_started = next(event for event in result.trace if event.event_type == "run_started")
    assert run_started.payload["strategy_profile"]["name"] == "balanced"
    assert "Orchestrator Agent" in runtime.get_run_replay(result.run_id or "")["workspace"]["private_context"]["orchestrator"]["system_prompt"]
    replay = runtime.get_run_replay(result.run_id or "")
    orchestrator_context = replay["workspace"]["private_context"]["orchestrator"]
    assert orchestrator_context["plan_explanation"]["steps"]
    assert orchestrator_context["delegation_explanations"]
    assert any(
        event.payload.get("delegation_explanation")
        for event in result.trace
        if event.event_type == "delegation_started"
    )


def test_v2_runtime_labels_answer_only_coder_output_as_final_product(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace-answer-only.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()
    registry.register(TwoStepPlannerAgent())
    registry.register(FakeAnalystAgent())
    registry.register(AnswerOnlyCoderAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    result = runtime.run(
        provider=DummyProvider(),
        model="dummy-model",
        task="根据知识库内容，写一个 OpenCV C++ 直方图匹配的算法。",
        session_id="test-session",
        tool_registry=ToolRegistry(workspace_root=tmp_path),
        workspace_root=tmp_path,
        max_steps=6,
    )

    assert result.status == "completed"
    assert "最终产出：完整算法：计算源图和参考图 CDF" in result.final_output
    assert "代码改动：基于知识库给出 OpenCV" not in result.final_output
    replay = runtime.get_run_replay(result.run_id or "")
    assert replay["workspace"]["latest_patch_summary"] == ""


def test_v2_runtime_skips_disabled_tester_agent(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace-disabled-tester.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()
    registry.register(FakePlannerAgent())
    registry.register(FakeAnalystAgent())
    registry.register(FakeCoderAgent())
    registry.register(FakeTesterAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    result = runtime.run(
        provider=DummyProvider(),
        model="dummy-model",
        task="修改代码但本次不运行测试",
        session_id="test-session",
        tool_registry=ToolRegistry(workspace_root=tmp_path),
        workspace_root=tmp_path,
        max_steps=6,
        enabled_agents={"planner", "analyst", "coder"},
    )

    assert result.status == "completed"
    assert result.step_count == 2
    assert not any(event.actor == "tester" for event in result.trace)
    replay = runtime.get_run_replay(result.run_id or "")
    assert replay["workspace"]["latest_test_result"] is None
    current_plan = replay["workspace"]["current_plan"]
    assert current_plan["metadata"]["skipped_disabled_agents"][0]["disabled_agent"] == "tester"
    assert "Tester 被本次运行配置禁用" in current_plan["metadata"]["disabled_agent_adjustments"][0]
    coder_step = next(step for step in current_plan["steps"] if step["suggested_agent"] == "coder")
    assert "Tester 已禁用" in coder_step["disabled_agent_adjustment"]


def test_v2_runtime_fails_fast_when_coder_fails(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace-fail.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()
    registry.register(TwoStepPlannerAgent())
    registry.register(FakeAnalystAgent())
    registry.register(FailingFakeCoderAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    result = runtime.run(
        provider=DummyProvider(),
        model="dummy-model",
        task="验证失败路径",
        session_id="test-session",
        tool_registry=ToolRegistry(workspace_root=tmp_path),
        workspace_root=tmp_path,
        max_steps=6,
        max_replans=0,
    )

    assert result.status == "failed"
    assert "无法生成可靠改动" in (result.final_output or "")
    assert any(event.event_type == "run_failed" for event in (result.trace or []))


def test_v2_runtime_does_not_complete_bugfix_after_failed_test_and_analysis_only_replan(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace-incomplete.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()

    class TestThenAnalysisPlannerAgent(AgentBase):
        def __init__(self) -> None:
            super().__init__(
                AgentSpec(
                    agent_id="planner",
                    role="planner",
                    description="test then analysis planner",
                    capabilities=["plan"],
                )
            )
            self.call_count = 0

        def run(
            self,
            *,
            task: AgentTask,
            workspace: SharedWorkspace,
            context: AgentContext,
            prompt_context: dict[str, object],
        ) -> AgentResult:
            self.call_count += 1
            if self.call_count == 1:
                plan = Plan(
                    summary="first plan",
                    steps=[
                        PlanStep(
                            title="复现问题",
                            goal="运行测试复现登录失败",
                            type="testing",
                            suggested_agent="tester",
                        )
                    ],
                )
            else:
                plan = Plan(
                    summary="analysis only replan",
                    steps=[
                        PlanStep(
                            title="分析项目",
                            goal="分析登录相关项目结构",
                            type="analysis",
                            suggested_agent="analyst",
                        )
                    ],
                )
            return AgentResult(
                task_id=task.task_id,
                agent_id="planner",
                status="completed",
                summary="planned",
                output_data={"plan": plan.model_dump()},
            )

    registry.register(TestThenAnalysisPlannerAgent())
    registry.register(FakeAnalystAgent())
    registry.register(FailingNoTestsTesterAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    result = runtime.run(
        provider=DummyProvider(),
        model="dummy-model",
        task="帮我修复项目中无法登录的bug",
        session_id="test-session",
        tool_registry=ToolRegistry(workspace_root=tmp_path),
        workspace_root=tmp_path,
        max_steps=4,
        max_replans=1,
    )

    assert result.status == "failed"
    assert "未完成原因" in result.final_output
    assert "最后一次验证未通过" in result.final_output
    assert any(event.event_type == "run_failed" for event in result.trace)


def test_v2_runtime_merges_analyst_results_across_steps(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace-merge.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()

    class TwoAnalysisPlannerAgent(AgentBase):
        def __init__(self) -> None:
            super().__init__(
                AgentSpec(
                    agent_id="planner",
                    role="planner",
                    description="two-step planner",
                    capabilities=["plan"],
                )
            )

        def run(
            self,
            *,
            task: AgentTask,
            workspace: SharedWorkspace,
            context: AgentContext,
            prompt_context: dict[str, object],
        ) -> AgentResult:
            plan = Plan(
                summary="analysis only",
                steps=[
                    PlanStep(title="看目录", goal="扫描目录结构", type="analysis", suggested_agent="analyst"),
                    PlanStep(title="做总结", goal="总结目录结构和模块边界", type="analysis", suggested_agent="analyst"),
                ],
            )
            return AgentResult(
                task_id=task.task_id,
                agent_id="planner",
                status="completed",
                summary="planned",
                output_data={"plan": plan.model_dump()},
            )

    registry.register(TwoAnalysisPlannerAgent())
    registry.register(MergingAnalystAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    result = runtime.run(
        provider=DummyProvider(),
        model="dummy-model",
        task="分析 Monica 项目结构",
        session_id="test-session",
        tool_registry=ToolRegistry(workspace_root=tmp_path),
        workspace_root=tmp_path,
        max_steps=4,
    )

    assert result.status == "completed"
    assert "项目分析：总结阶段补充了模块边界。" in result.final_output
    assert "模块职责：src: 应用源码目录。；domain: 领域模型目录。" in result.final_output
    assert "关键文件：build.gradle.kts(构建入口), settings.gradle.kts(模块装配入口)" in result.final_output
    assert str(tmp_path.resolve()) not in result.final_output
    assert "开发提示：先理解构建脚本。；确认 src 与 domain 的边界。" in result.final_output


def test_v2_runtime_propagates_rag_id_to_planner_and_analysis_steps(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace-rag-id.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()
    captured: dict[str, object] = {}

    class RagAwarePlannerAgent(AgentBase):
        def __init__(self) -> None:
            super().__init__(
                AgentSpec(
                    agent_id="planner",
                    role="planner",
                    description="rag aware planner",
                    capabilities=["plan"],
                )
            )

        def run(
            self,
            *,
            task: AgentTask,
            workspace: SharedWorkspace,
            context: AgentContext,
            prompt_context: dict[str, object],
        ) -> AgentResult:
            captured["planner_rag_id"] = task.input_data.get("rag_id")
            captured["planner_rag_ids"] = task.input_data.get("rag_ids")
            plan = Plan(
                summary="one analysis step",
                steps=[PlanStep(title="检索文档", goal="先查知识库", type="analysis", suggested_agent="analyst")],
            )
            return AgentResult(
                task_id=task.task_id,
                agent_id="planner",
                status="completed",
                summary="planned",
                output_data={"plan": plan.model_dump()},
            )

    class RagAwareAnalystAgent(AgentBase):
        def __init__(self) -> None:
            super().__init__(
                AgentSpec(
                    agent_id="analyst",
                    role="analyst",
                    description="rag aware analyst",
                    capabilities=["analysis"],
                )
            )

        def run(
            self,
            *,
            task: AgentTask,
            workspace: SharedWorkspace,
            context: AgentContext,
            prompt_context: dict[str, object],
        ) -> AgentResult:
            captured["analyst_rag_id"] = task.input_data.get("rag_id")
            captured["analyst_rag_ids"] = task.input_data.get("rag_ids")
            return AgentResult(
                task_id=task.task_id,
                agent_id="analyst",
                status="completed",
                summary="分析完成",
                output_data={"project_summary": "ok"},
            )

    registry.register(RagAwarePlannerAgent())
    registry.register(RagAwareAnalystAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    result = runtime.run(
        provider=DummyProvider(),
        model="dummy-model",
        task="根据知识库回答问题",
        session_id="test-session",
        tool_registry=ToolRegistry(workspace_root=tmp_path),
        workspace_root=tmp_path,
        max_steps=2,
        rag_id="opencv_algo",
        rag_ids=["opencv_algo", "backend_java"],
    )

    assert result.status == "completed"
    assert captured["planner_rag_id"] == "opencv_algo"
    assert captured["planner_rag_ids"] == ["opencv_algo", "backend_java"]
    assert captured["analyst_rag_id"] == "opencv_algo"
    assert captured["analyst_rag_ids"] == ["opencv_algo", "backend_java"]


def test_v2_runtime_can_disable_rag_for_plain_runs(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace-rag-disabled.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()
    captured: dict[str, object] = {}

    class PlannerWithoutRagAgent(AgentBase):
        def __init__(self) -> None:
            super().__init__(
                AgentSpec(
                    agent_id="planner",
                    role="planner",
                    description="planner",
                    capabilities=["plan"],
                )
            )

        def run(
            self,
            *,
            task: AgentTask,
            workspace: SharedWorkspace,
            context: AgentContext,
            prompt_context: dict[str, object],
        ) -> AgentResult:
            captured["planner_input"] = dict(task.input_data)
            plan = Plan(
                summary="one analysis step",
                steps=[PlanStep(title="分析项目", goal="分析项目", type="analysis", suggested_agent="analyst")],
            )
            return AgentResult(
                task_id=task.task_id,
                agent_id="planner",
                status="completed",
                summary="planned",
                output_data={"plan": plan.model_dump()},
            )

    class AnalystWithoutRagAgent(AgentBase):
        def __init__(self) -> None:
            super().__init__(
                AgentSpec(
                    agent_id="analyst",
                    role="analyst",
                    description="analyst",
                    capabilities=["analysis"],
                )
            )

        def run(
            self,
            *,
            task: AgentTask,
            workspace: SharedWorkspace,
            context: AgentContext,
            prompt_context: dict[str, object],
        ) -> AgentResult:
            captured["analyst_input"] = dict(task.input_data)
            return AgentResult(
                task_id=task.task_id,
                agent_id="analyst",
                status="completed",
                summary="分析完成",
                output_data={"project_summary": "ok"},
            )

    registry.register(PlannerWithoutRagAgent())
    registry.register(AnalystWithoutRagAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    result = runtime.run(
        provider=DummyProvider(),
        model="dummy-model",
        task="帮我分析项目",
        session_id="test-session",
        tool_registry=ToolRegistry(workspace_root=tmp_path),
        workspace_root=tmp_path,
        max_steps=2,
        use_rag=False,
        rag_id="opencv_algo",
        rag_ids=["opencv_algo", "backend_java"],
    )

    assert result.status == "completed"
    assert captured["planner_input"] == {"rag_enabled": False}
    assert captured["analyst_input"].get("rag_enabled") is False
    assert "rag_id" not in captured["analyst_input"]
    assert "rag_ids" not in captured["analyst_input"]


def test_v2_runtime_rejects_rag_id_that_collapses_to_default(tmp_path: Path) -> None:
    db = SQLiteDB(tmp_path / "trace-rag-invalid.sqlite3")
    trace_repository = SQLiteTraceRepository(db)
    registry = AgentRegistry()
    registry.register(FakePlannerAgent())
    runtime = OrchestratorRuntime(registry=registry, trace_repository=trace_repository)

    with pytest.raises(RagIdValidationError, match="规范化后等同于 default"):
        runtime.run(
            provider=DummyProvider(),
            model="dummy-model",
            task="hello",
            session_id="test-session",
            tool_registry=ToolRegistry(workspace_root=tmp_path),
            workspace_root=tmp_path,
            max_steps=1,
            rag_id="@@@",
        )


class BoundaryAgent(AgentBase):
    """模拟测试失败、角色异常和重新规划，记录实际收到的任务。"""

    def __init__(self, name: str, *, retries: int = 1, mode: str = "retry") -> None:
        super().__init__(AgentSpec(agent_id=name, role=name, description=name))
        self.calls: list[AgentTask] = []
        self.retries = retries
        self.mode = mode

    def run(
        self,
        *,
        task: AgentTask,
        workspace: SharedWorkspace,
        context: AgentContext,
        prompt_context: dict[str, object],
    ) -> AgentResult:
        self.calls.append(task)
        result = AgentResult(
            task_id=task.task_id,
            agent_id=self.spec.agent_id,
            status="completed",
            summary="ok",
            usage=RunUsage(total_tokens=1),
            metrics=RunMetrics(llm_call_count=1),
        )
        if self.spec.agent_id == "planner":
            step = PlanStep(title="验证", type="testing", suggested_agent="tester", max_retries=self.retries)
            result.output_data["plan"] = Plan(steps=[step]).model_dump()
        elif self.spec.agent_id == "tester":
            if self.mode == "exception":
                raise RuntimeError("tester offline")
            if self.mode == "invalid":
                return result
            result.status = "completed" if self.mode == "contradictory" else "retryable"
            report = TestReport(status="failed", executed_command="pytest", summary="assertion failed")
            result.output_data["test_report"] = report.model_dump()
        return result


@pytest.mark.parametrize("enabled,retries,expected", [(False, 1, 0), (True, 0, 0), (True, 1, 1)])
def test_v2_feedback_respects_policy_and_persists_failure(
    tmp_path: Path,
    enabled: bool,
    retries: int,
    expected: int,
) -> None:
    registry = AgentRegistry()
    planner = BoundaryAgent("planner", retries=retries)
    coder = BoundaryAgent("coder")
    tester = BoundaryAgent("tester")
    for agent in (planner, coder, tester):
        registry.register(agent)
    runtime = OrchestratorRuntime(registry=registry, trace_repository=SQLiteTraceRepository(SQLiteDB()))
    result = runtime.run(
        provider=DummyProvider(),
        model="test",
        task="检查测试",
        session_id="test",
        tool_registry=ToolRegistry(tmp_path),
        workspace_root=tmp_path,
        max_steps=5,
        max_replans=0,
        enabled_agents=["tester", "coder"] if enabled else ["tester"],
    )
    assert result.status == "failed"
    assert len(coder.calls) == expected
    assert len(tester.calls) == 1 + expected
    assert result.usage.total_tokens == result.metrics.llm_call_count == 2 + expected * 2
    replay = runtime.get_run_replay(result.run_id)
    step = replay["workspace"]["current_plan"]["steps"][0]
    assert step["status"] == "failed" and step["retry_count"] == expected


@pytest.mark.parametrize("mode", ["exception", "invalid", "contradictory"])
def test_v2_delegation_error_is_auditable_and_replan_preserves_disabled_rag(tmp_path: Path, mode: str) -> None:
    registry = AgentRegistry()
    planner = BoundaryAgent("planner")
    registry.register(planner)
    registry.register(BoundaryAgent("tester", mode=mode))
    runtime = OrchestratorRuntime(registry=registry, trace_repository=SQLiteTraceRepository(SQLiteDB()))
    result = runtime.run(
        provider=DummyProvider(),
        model="test",
        task="检查",
        session_id="test",
        tool_registry=ToolRegistry(tmp_path),
        workspace_root=tmp_path,
        use_rag=False,
    )
    assert result.status == "failed"
    assert result.trace[-1].event_type == "run_failed"
    assert len(planner.calls) == 2
    assert planner.calls[-1].input_data["rag_enabled"] is False
    assert "rag_id" not in planner.calls[-1].input_data
    assert result.usage.total_tokens >= 2
    replay = runtime.get_run_replay(result.run_id)
    assert replay["run"]["status"] == "failed"
    assert replay["workspace"]["latest_test_result"]["status"] == "blocked"
    assert all(d["status"] == "failed" for d in replay["delegations"] if d["target_agent"] == "tester")


def test_v2_filters_actual_executor_and_rejects_empty_plan(tmp_path: Path) -> None:
    registry = AgentRegistry()
    registry.register(BoundaryAgent("planner"))
    registry.register(BoundaryAgent("tester"))
    runtime = OrchestratorRuntime(registry=registry, trace_repository=SQLiteTraceRepository(SQLiteDB()))
    plan = Plan(
        steps=[
            PlanStep(title="隐式编码"),
            PlanStep(title="外部编码", type="coding", executor="external", suggested_agent="coder"),
        ]
    )
    filtered = runtime._filter_plan_by_enabled_agents(plan=plan, enabled_agents={"tester"})
    assert not filtered.steps
    result = runtime.run(
        provider=DummyProvider(),
        model="test",
        task="检查",
        session_id="test",
        tool_registry=ToolRegistry(tmp_path),
        workspace_root=tmp_path,
        enabled_agents=[],
    )
    assert result.status == "failed"
    assert result.step_count == 0


def test_v2_snapshot_ignores_symlinks_outside_workspace(tmp_path: Path) -> None:
    from app.v2.agent_impls.workspace_diff import snapshot_workspace

    root = tmp_path / "work"
    root.mkdir()
    (tmp_path / "other.txt").write_text("other project", encoding="utf-8")
    (root / "link.txt").symlink_to(tmp_path / "other.txt")
    (root / "source.py").write_text("ok", encoding="utf-8")
    assert snapshot_workspace(root) == {"source.py": "ok"}
