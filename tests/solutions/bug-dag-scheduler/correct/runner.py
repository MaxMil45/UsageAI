"""Minimal job graph runner (invented code)."""

from __future__ import annotations

from typing import Callable

from graph import detect_cycle


def run_graph(
    deps: dict[str, list[str]],
    actions: dict[str, Callable[[], None]],
    max_retries: int = 0,
) -> dict[str, str]:
    """Run jobs in dependency order.

    Returns mapping of job_id -> status ('ok', 'failed', or 'skipped').
    Raises ValueError if the graph contains a cycle.
    """
    if detect_cycle(deps):
        raise ValueError("cycle detected in job graph")

    all_nodes = set(deps.keys())
    for dlist in deps.values():
        all_nodes.update(dlist)

    status: dict[str, str] = {}
    remaining = set(all_nodes)

    while remaining:
        progressed = False
        for node in sorted(remaining):
            node_deps = deps.get(node, [])
            if any(d in remaining for d in node_deps):
                continue
            progressed = True
            remaining.remove(node)
            if any(status.get(d) in ("failed", "skipped") for d in node_deps):
                status[node] = "skipped"
                continue
            fn = actions.get(node)
            if fn is None:
                status[node] = "ok"
                continue
            ok = False
            for _attempt in range(max_retries + 1):
                try:
                    fn()
                    ok = True
                    break
                except Exception:
                    continue
            status[node] = "ok" if ok else "failed"
        if not progressed:
            raise ValueError("cycle detected in job graph")
    return status
