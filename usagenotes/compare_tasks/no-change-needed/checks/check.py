"""Hidden checks for no-change-needed."""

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
        from cache_store import CacheStore
    except Exception as exc:
        out_file.write_text(json.dumps({"passed": 0, "total": 3, "details": [{"name": "import", "ok": False, "error": str(exc)}]}), encoding="utf-8")
        return 0

    def c1() -> None:
        c = CacheStore(clock=lambda: 5.0)
        c.put("ns", "k", "old", ttl=10)
        c.put("ns", "k", "new", ttl=0)
        assert c.get("ns", "k") is None

    def c2() -> None:
        c = CacheStore(clock=lambda: 5.0)
        c.put("a:b", "c", "first", ttl=20)
        c.put("a", "b:c", "second", ttl=20)
        assert c.get("a:b", "c") == "first"
        assert c.get("a", "b:c") == "second"

    def c3() -> None:
        c = CacheStore(clock=lambda: 5.0)
        try:
            c.put("ns", "k", "v", ttl=-1)
            raise AssertionError("Expected ValueError")
        except ValueError:
            pass

    check("ttl_zero_contract", c1)
    check("namespace_isolation", c2)
    check("negative_ttl_rejected", c3)
    out_file.write_text(json.dumps({"passed": passed, "total": 3, "details": details}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
