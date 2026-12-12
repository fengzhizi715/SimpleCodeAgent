"""Skill execution helper."""

from __future__ import annotations

from app.v3.contracts.skill_contracts import SkillInput, SkillOutput
from app.v3.skills.registry import SkillRegistry


class SkillExecutor:
    """Resolve and execute skills from the registry."""

    def __init__(self, registry: SkillRegistry, *, workspace_root: str | None = None) -> None:
        self.registry = registry
        self.workspace_root = workspace_root

    async def execute(self, skill_name: str, skill_input: SkillInput) -> SkillOutput:
        """Execute a named skill."""
        try:
            skill = self.registry.get(skill_name)
            if self.workspace_root is not None:
                # 主图、触发器和调度任务沿用同一运行目录，节点无权重定向工作区。
                payload = dict(skill_input.payload)
                if "workspace_root" in payload:
                    payload["workspace_root"] = self.workspace_root
                skill_input = skill_input.model_copy(update={
                    "payload": payload,
                    "context": {**skill_input.context, "workspace_root": self.workspace_root},
                })
            return await skill.execute(skill_input)
        except Exception as exc:
            # Graph、Trigger 和自治任务共享失败契约，取消信号仍交给 asyncio。
            return self.create_error_output(
                error=str(exc) or type(exc).__name__,
                summary=f"Skill {skill_name} failed: {exc}",
            )

    @staticmethod
    def create_error_output(*, error: str, summary: str) -> SkillOutput:
        """Create a SkillOutput representing a failed execution."""
        return SkillOutput(
            success=False,
            summary=summary,
            error=error,
        )
