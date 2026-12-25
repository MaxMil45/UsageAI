"""Event routing rules (invented code)."""

from __future__ import annotations


def route(events: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    """Double weight on odd timestamps; drop events with effective weight < 3."""
    out: list[tuple[str, int, int]] = []
    for eid, ts, weight in events:
        eff = weight * 2 if (ts % 2 == 1) else weight
        if eff >= 3:
            out.append((eid, ts, eff))
    return out
