"""Event ingestion with dedup window (invented code)."""

from __future__ import annotations


def ingest(raw_events: list[tuple[str, int, int]], dedup_window: int) -> list[tuple[str, int, int]]:
    """Drop duplicate event ids seen within `dedup_window` time units (inclusive)."""
    last_seen: dict[str, int] = {}
    out: list[tuple[str, int, int]] = []
    for eid, ts, weight in raw_events:
        prev = last_seen.get(eid)
        if prev is not None and (ts - prev) <= dedup_window:
            continue
        last_seen[eid] = ts
        out.append((eid, ts, weight))
    return out
