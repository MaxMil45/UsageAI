"""Shared runner for the hidden checks: each case passes unless it raises."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def run(*cases) -> None:
    ws = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(ws))
    details = []
    for case in cases:
        try:
            case(ws)
            details.append({"name": case.__name__, "ok": True})
        except BaseException as exc:
            details.append({"name": case.__name__, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    passed = sum(d["ok"] for d in details)
    Path(sys.argv[2]).write_text(
        json.dumps({"passed": passed, "total": len(cases), "details": details}), encoding="utf-8"
    )


def raises(kind, fn, *args) -> None:
    try:
        fn(*args)
    except kind:
        return
    raise AssertionError(f"expected {kind.__name__}")
