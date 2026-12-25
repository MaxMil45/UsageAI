"""Paired, task-by-task comparison of two models, and what a set of this size can detect."""

from __future__ import annotations

import math
import statistics
from typing import Any

ALPHA = 0.05
# Assumed spread of log(tokens of A / tokens of B) across tasks, used until both models have run.
ASSUMED_LOG_SD = 0.5
# Two-sided 5% points of Student's t for 1 to 30 degrees of freedom.
_T95 = (12.71, 4.30, 3.18, 2.78, 2.57, 2.45, 2.36, 2.31, 2.26, 2.23, 2.20, 2.18, 2.16, 2.14, 2.13,
        2.12, 2.11, 2.10, 2.09, 2.09, 2.08, 2.07, 2.07, 2.06, 2.06, 2.06, 2.05, 2.05, 2.05, 2.04)
_Z80 = 0.842  # for an 80% chance of finding the difference


def _t95(df: int) -> float:
    return _T95[df - 1] if df <= len(_T95) else 1.96


def sign_test(wins: int, losses: int) -> float:
    """Exact two-sided p for tasks that only one of two models solved."""
    n = wins + losses
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(wins, losses) + 1)) / 2**n
    return min(1.0, 2.0 * tail)


def smallest_pass_gap(tasks: int) -> float | None:
    """Smallest pass-rate gap found 80% of the time, if only the stronger model ever wins a task."""
    needed = next((k for k in range(1, tasks + 1) if sign_test(k, 0) < ALPHA), None)
    if needed is None:
        return None
    for step in range(1, 101):
        d = step / 100.0
        power = sum(math.comb(tasks, k) * d**k * (1 - d) ** (tasks - k) for k in range(needed, tasks + 1))
        if power >= 0.8:
            return d
    return 1.0


def smallest_token_ratio(tasks: int, log_sd: float = ASSUMED_LOG_SD) -> float | None:
    """Smallest token ratio found 80% of the time by a paired t-test on log tokens."""
    if tasks < 2:
        return None
    return math.exp((_t95(tasks - 1) + _Z80) * log_sd / math.sqrt(tasks))


def detectable_lines(tasks: int, log_sd: float | None = None) -> list[str]:
    gap = smallest_pass_gap(tasks)
    ratio = smallest_token_ratio(tasks, ASSUMED_LOG_SD if log_sd is None else log_sd)
    basis = "assumed" if log_sd is None else "seen in these runs"
    passes = (
        f"Pass rate: with {tasks} tasks, only a gap of about {gap * 100:.0f} points or more is likely to be found "
        "(80% chance; exact sign test on tasks only one model solved, p<0.05, best case where the "
        "weaker model never wins a task)."
        if gap is not None
        else f"Pass rate: {tasks} tasks are too few to find any difference (exact sign test, p<0.05)."
    )
    tokens = (
        f"Tokens: only a difference of about {ratio:.2f}x or more is likely to be found "
        f"(80% chance; paired t-test on log tokens per task, p<0.05, spread {basis}: "
        f"{ASSUMED_LOG_SD if log_sd is None else log_sd:.2f})."
        if ratio is not None
        else "Tokens: too few tasks to compare."
    )
    return [passes, tokens]


def compare_pair(a: dict[str, tuple[float, float]], b: dict[str, tuple[float, float]]) -> dict[str, Any]:
    """Compare {task_id: (share of runs solved, mean tokens)} of two models on the tasks both ran."""
    shared = sorted(set(a) & set(b))
    wins = sum(1 for t in shared if a[t][0] > b[t][0])
    losses = sum(1 for t in shared if a[t][0] < b[t][0])
    logs = [math.log(a[t][1] / b[t][1]) for t in shared if a[t][1] > 0 and b[t][1] > 0]
    out: dict[str, Any] = {
        "tasks": len(shared),
        "only_a": wins,
        "only_b": losses,
        "p_pass": sign_test(wins, losses),
        "pass_differs": sign_test(wins, losses) < ALPHA,
        "token_tasks": len(logs),
        "token_ratio": None,
        "log_sd": None,
        "tokens_differ": False,
    }
    if len(logs) >= 2:
        mean, sd = statistics.mean(logs), statistics.stdev(logs)
        out["token_ratio"] = math.exp(mean)
        out["log_sd"] = sd
        out["tokens_differ"] = (
            abs(mean) > 1e-9 and (sd == 0 or abs(mean) / (sd / math.sqrt(len(logs))) > _t95(len(logs) - 1))
        )
    return out
