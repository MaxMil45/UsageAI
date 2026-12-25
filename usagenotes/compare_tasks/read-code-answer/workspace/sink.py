"""Batch sink with partial flush rule (invented code)."""

from __future__ import annotations


def flush(events: list[tuple[str, int, int]], batch_size: int) -> tuple[int, int]:
    """Emit full batches of size `batch_size`; drop any leftover partial batch.

    Returns (emitted_count, checksum) where checksum sums eff_weight * (index + 1)
    over emitted events in order.
    """
    full_count = (len(events) // batch_size) * batch_size
    emitted = events[:full_count]
    checksum = sum(weight * (idx + 1) for idx, (_, _, weight) in enumerate(emitted))
    return len(emitted), checksum
