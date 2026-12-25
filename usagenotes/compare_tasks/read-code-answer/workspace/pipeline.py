"""Pipeline driver (invented code)."""

from __future__ import annotations

from ingest import ingest
from router import route
from sink import flush

DEMO_EVENTS = [
    ("a", 1, 2),
    ("b", 2, 2),
    ("a", 5, 3),
    ("c", 7, 1),
    ("b", 8, 4),
    ("a", 11, 2),
    ("d", 12, 5),
    ("c", 13, 2),
    ("e", 14, 3),
    ("e", 20, 1),
    ("f", 21, 3),
]


def run_demo() -> dict[str, int]:
    step1 = ingest(DEMO_EVENTS, dedup_window=5)
    step2 = route(step1)
    count, checksum = flush(step2, batch_size=3)
    return {"emitted_events": count, "checksum": checksum}
