"""Hidden checks for bug-dag-scheduler."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    ws = Path(sys.argv[1]).resolve()
    out_file = Path(sys.argv[2]).resolve()
    sys.path.insert(0, str(ws))
    passed = 0
    details: list[dict[str, object]] = []

    def check(name: str, fn) -> None:
        nonlocal passed
        try:
            fn()
            passed += 1
            details.append({"name": name, "ok": True})
        except Exception as exc:
            details.append({"name": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"})

    try:
        from graph import detect_cycle
        from runner import run_graph
    except Exception as exc:
        out_file.write_text(json.dumps({"passed": 0, "total": 5, "details": [{"name": "import", "ok": False, "error": str(exc)}]}), encoding="utf-8")
        return 0

    def c1() -> None:
        # Diamond DAG is NOT a cycle.
        deps = {"d": ["b", "c"], "b": ["a"], "c": ["a"], "a": []}
        assert detect_cycle(deps) is False
        st = run_graph(deps, {})
        assert st == {"a": "ok", "b": "ok", "c": "ok", "d": "ok"}

    def c2() -> None:
        # Indirect cycle IS detected.
        assert detect_cycle({"a": ["b"], "b": ["c"], "c": ["a"]}) is True
        # Self cycle IS detected.
        assert detect_cycle({"x": ["x"]}) is True

    def c3() -> None:
        # Retry succeeds on second attempt; downstream runs normally.
        tries = {"a": 0}
        def flaky() -> None:
            tries["a"] += 1
            if tries["a"] < 2:
                raise RuntimeError("transient")
        st = run_graph({"b": ["a"], "a": []}, {"a": flaky}, max_retries=1)
        assert st == {"a": "ok", "b": "ok"} and tries["a"] == 2

    def c4() -> None:
        # Permanent failure skips BOTH direct and transitive downstream jobs,
        # while independent branch still succeeds.
        def boom() -> None:
            raise RuntimeError("permanent")
        deps = {"mid": ["root"], "leaf": ["mid"], "other": []}
        st = run_graph(deps, {"root": boom}, max_retries=0)
        assert st == {"root": "failed", "mid": "skipped", "leaf": "skipped", "other": "ok"}, st

    def c5() -> None:
        # Cycle reachable only from a node with no outgoing entry in deps keys.
        assert detect_cycle({"entry": ["a"], "a": ["b"], "b": ["a"]}) is True

    check("diamond_not_cycle", c1)
    check("cycles_detected", c2)
    check("retry_unblocks_downstream", c3)
    check("transitive_skip_on_failure", c4)
    check("indirect_entry_cycle", c5)
    out_file.write_text(json.dumps({"passed": passed, "total": 5, "details": details}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
