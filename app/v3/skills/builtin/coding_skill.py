"""Built-in coding skill for V3."""

from __future__ import annotations

from enum import Enum

from app.v3.adapters.v2_agent_adapter import V2AgentAdapter
from app.v3.skills.base import Skill
from app.v3.contracts.skill_contracts import SkillInput, SkillOutput, SkillSpec


class CodingExecutionMode(str, Enum):
    """Supported coding execution backends for the V3 coding skill."""

    INTERNAL = "internal"
    EXTERNAL = "external"


class CodingSkill(Skill):
    """Run coding through an internal or external backend and preserve the actual result."""

    def __init__(
        self,
        spec: SkillSpec,
        *,
        internal_agent_adapter: V2AgentAdapter | None = None,
        external_agent_adapter: V2AgentAdapter | None = None,
    ) -> None:
        super().__init__(spec)
        self.internal_agent_adapter = internal_agent_adapter
        self.external_agent_adapter = external_agent_adapter

    async def execute(self, skill_input: SkillInput) -> SkillOutput:
        goal = str(skill_input.payload.get("goal", "")).strip()
        mode = self._resolve_execution_mode(skill_input)
        agent_adapter = (
            self.external_agent_adapter if mode == CodingExecutionMode.EXTERNAL else self.internal_agent_adapter
        )
        if agent_adapter is None:
            return SkillOutput(success=False, summary=f"No {mode.value} coding adapter", error="missing_adapter")
        analysis = dict(skill_input.context.get("analyze_repo") or {})
        docs = skill_input.context.get("retrieve_docs")
        if isinstance(docs, dict):
            analysis["docs_context"] = docs
        try:
            result = await agent_adapter.run(
                {
                    "run_id": skill_input.run_id,
                    "node_id": skill_input.context.get("current_node_id", "coding"),
                    "goal": goal,
                    "execution_mode": mode.value,
                    "workspace_root": (
                        skill_input.context.get("workspace_root") or skill_input.payload.get("workspace_root")
                    ),
                    "analysis_context": analysis,
                    "latest_test_result": skill_input.context.get("last_test_result"),
                    "constraints": skill_input.payload.get("constraints", []),
                    "success_criteria": skill_input.payload.get("success_criteria", []),
                    "external_agent": skill_input.payload.get("external_agent"),
                    "preferred_agent": skill_input.payload.get("preferred_agent"),
                    "allow_raw_external_command": skill_input.payload.get("allow_raw_external_command", False),
                    "external_command": skill_input.payload.get("external_command"),
                    "external_timeout_seconds": skill_input.payload.get("external_timeout_seconds", 300),
                    "codex_template": skill_input.payload.get("codex_template"),
                    "cursor_template": skill_input.payload.get("cursor_template"),
                    "cursor_cli_path": skill_input.payload.get("cursor_cli_path"),
                    "codex_cli_path": skill_input.payload.get("codex_cli_path"),
                }
            )
        except Exception as exc:
            return SkillOutput(success=False, summary=f"{mode.value} coding adapter failed", error=str(exc))

        result["execution_mode"] = mode.value
        changes: list[str] = []
        for key in ("changed_files", "modified_files", "created_files", "deleted_files"):
            paths = result.get(key)
            if isinstance(paths, list):
                changes.extend(path for path in paths if isinstance(path, str) and path.strip())
        result["changed_files"] = list(dict.fromkeys(changes))
        if result.get("status", "completed") != "completed" or result.get("ok") is False:
            summary = str(result.get("summary") or f"{mode.value} coding failed")
            return SkillOutput(
                success=False,
                summary=summary,
                data=result,
                error=str(result.get("error") or result.get("error_message") or summary),
            )

        source = skill_input.context.get("source_event")
        if not changes and isinstance(source, dict) and source.get("event_type") == "test_failed":
            return SkillOutput(
                success=False,
                summary="Recovery produced no file changes",
                error="no_code_changes",
                data=result,
            )
        summary = str(result.get("summary") or f"Coding completed ({mode.value})")
        if changes:
            result.setdefault("patch_summary", summary)
        return SkillOutput(success=True, summary=summary, data=result)

    def _resolve_execution_mode(self, skill_input: SkillInput) -> CodingExecutionMode:
        raw = (
            str(
                skill_input.payload.get("execution_mode")
                or skill_input.payload.get("coding_mode")
                or skill_input.context.get("coding_execution_mode")
                or CodingExecutionMode.INTERNAL.value
            )
            .strip()
            .lower()
        )
        if raw == CodingExecutionMode.EXTERNAL.value:
            return CodingExecutionMode.EXTERNAL
        return CodingExecutionMode.INTERNAL
