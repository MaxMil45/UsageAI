"""Hidden checks for feature-rate-limiter."""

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
        from limiter import TenantRateLimiter
    except Exception as exc:
        out_file.write_text(json.dumps({"passed": 0, "total": 5, "details": [{"name": "import", "ok": False, "error": str(exc)}]}), encoding="utf-8")
        return 0

    def c1() -> None:
        rl = TenantRateLimiter(2, 10.0)
        d1 = rl.check("a", now=100.0)
        d2 = rl.check("a", now=102.0)
        d3 = rl.check("a", now=103.0)
        assert d1.allowed and d1.remaining == 1
        assert d2.allowed and d2.remaining == 0
        assert (not d3.allowed) and d3.remaining == 0
        assert abs(d3.retry_after - 7.0) < 1e-6, d3.retry_after

    def c2() -> None:
        # Sliding window boundary: oldest event expires at exactly window_seconds.
        rl = TenantRateLimiter(2, 10.0)
        assert rl.check("a", now=10.0).allowed
        assert rl.check("a", now=15.0).allowed
        assert not rl.check("a", now=19.9).allowed
        d = rl.check("a", now=20.0)
        assert d.allowed and d.remaining == 0
        assert rl.check("a", now=24.0).allowed is False

    def c3() -> None:
        # Tenant isolation.
        rl = TenantRateLimiter(1, 30.0)
        assert rl.check("t1", now=0.0).allowed
        assert not rl.check("t1", now=5.0).allowed
        assert rl.check("t2", now=5.0).allowed

    def c4() -> None:
        # Backwards clock jump must not crash or yield negative retry_after.
        rl = TenantRateLimiter(1, 10.0)
        assert rl.check("t1", now=100.0).allowed
        d = rl.check("t1", now=50.0)
        assert d.retry_after >= 0.0
        assert d.remaining >= 0

    def c5() -> None:
        # Injectable default clock works without explicit now=.
        t = [10.0]
        rl = TenantRateLimiter(1, 5.0, clock=lambda: t[0])
        assert rl.check("x").allowed
        t[0] = 12.0
        d = rl.check("x")
        assert not d.allowed and abs(d.retry_after - 3.0) < 1e-6
        t[0] = 16.0
        assert rl.check("x").allowed

    check("basic_enforcement_and_retry_after", c1)
    check("sliding_boundary", c2)
    check("tenant_isolation", c3)
    check("backwards_clock_safe", c4)
    check("injectable_clock", c5)
    out_file.write_text(json.dumps({"passed": passed, "total": 5, "details": details}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
