"""Job dependency graph helpers (invented code)."""

from __future__ import annotations


def detect_cycle(deps: dict[str, list[str]]) -> bool:
    """Return True if the directed dependency graph contains a cycle."""
    visited: set[str] = set()

    def dfs(node: str) -> bool:
        if node in visited:
            return True
        visited.add(node)
        for dep in deps.get(node, []):
            if dfs(dep):
                return True
        return False

    for node in deps:
        if node not in visited and dfs(node):
            return True
    return False
