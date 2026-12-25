"""Hidden checks for refactor-config-loader."""

from __future__ import annotations

import ast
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
        from config_loader import load_config
    except Exception as exc:
        out_file.write_text(json.dumps({"passed": 0, "total": 5, "details": [{"name": "import", "ok": False, "error": str(exc)}]}), encoding="utf-8")
        return 0

    def c1() -> None:
        cfg = load_config(
            base={"host": "a", "port": 1000, "debug": True, "workers": 2, "prefix": "/v1", "retries": 3},
            profile={"host": "b", "port": 2000, "debug": False},
            local={"host": "c", "workers": 4},
            env={"APP_HOST": "d", "APP_PORT": "3000"},
        )
        assert cfg == {"host": "d", "port": 3000, "debug": False, "workers": 4, "prefix": "/v1", "retries": 3}, cfg

    def c2() -> None:
        # Falsy values (0, False, "") must override truthy values.
        cfg = load_config(
            base={"debug": True, "prefix": "/api", "retries": 5},
            local={"debug": False, "prefix": "", "retries": 0},
        )
        assert cfg["debug"] is False
        assert cfg["prefix"] == ""
        assert cfg["retries"] == 0
        cfg2 = load_config(base={"debug": True, "prefix": "/api", "retries": 5}, env={"APP_DEBUG": "off", "APP_PREFIX": "", "APP_RETRIES": "0"})
        assert cfg2["debug"] is False and cfg2["prefix"] == "" and cfg2["retries"] == 0

    def c3() -> None:
        # None values must not clobber lower-precedence values.
        cfg = load_config(base={"host": "base-host", "port": 9090}, local={"host": None, "port": None})
        assert cfg["host"] == "base-host" and cfg["port"] == 9090

    def c4() -> None:
        # Exact error messages preserved.
        for fn, expected in (
            (lambda: load_config(base={"port": 0}), "port must be >= 1"),
            (lambda: load_config(env={"APP_WORKERS": "abc"}), "invalid int for workers"),
            (lambda: load_config(base={"debug": "maybe"}), "invalid bool for debug"),
            (lambda: load_config(base={"retries": True}), "invalid int for retries"),
        ):
            try:
                fn()
                raise AssertionError(f"Expected ValueError({expected!r})")
            except ValueError as exc:
                assert str(exc) == expected, f"got {str(exc)!r}, expected {expected!r}"

    def c5() -> None:
        # Structural refactor check: no function longer than 40 lines.
        src = (ws / "config_loader.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        max_len = 0
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ln = (node.end_lineno or node.lineno) - node.lineno + 1
                max_len = max(max_len, ln)
        assert max_len <= 40, f"longest function is {max_len} lines (expected <= 40)"

    check("precedence_order", c1)
    check("falsy_values_preserved", c2)
    check("none_does_not_override", c3)
    check("error_messages_preserved", c4)
    check("functions_shortened", c5)
    out_file.write_text(json.dumps({"passed": passed, "total": 5, "details": details}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
