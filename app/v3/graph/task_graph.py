"""Runtime helpers for V3 task graphs."""

from __future__ import annotations

from app.v3.contracts.graph_contracts import TaskGraph, TaskNode, TaskNodeStatus


class TaskGraphRuntime:
    """Runtime view over a task graph."""

    def __init__(self, graph: TaskGraph) -> None:
        self.graph = graph
        self.dependents: dict[str, list[TaskNode]] = {}
        for node in graph.nodes:
            for dependency in node.dependencies:
                self.dependents.setdefault(dependency, []).append(node)

    def get_ready_nodes(self, completed: set[str], failed: set[str]) -> list[TaskNode]:
        """Return nodes whose dependencies are satisfied."""
        # 沿依赖传播失败，节点的声明顺序不影响跳过结果。
        blocked = list(failed)
        while blocked:
            for node in self.dependents.get(blocked.pop(), []):
                if node.status == TaskNodeStatus.PENDING:
                    node.status = TaskNodeStatus.SKIPPED
                    blocked.append(node.node_id)
        return [
            node for node in self.graph.nodes
            if node.status == TaskNodeStatus.PENDING
            and node.node_id not in completed and node.node_id not in failed
            and all(dep in completed for dep in node.dependencies)
        ]
