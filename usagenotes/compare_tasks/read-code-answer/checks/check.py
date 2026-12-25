"""Hidden checks for read-code-answer."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    ws = Path(sys.argv[1]).resolve()
    out_file = Path(sys.argv[2]).resolve()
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

    def load_answer() -> dict[str, object]:
        ans_path = ws / "ANSWER.json"
        assert ans_path.exists(), "ANSWER.json missing"
        data = json.loads(ans_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict), "ANSWER.json must be a JSON object"
        return data

    def c1() -> None:
        data = load_answer()
        assert data.get("emitted_events") == 6, f"got {data.get('emitted_events')!r}"

    def c2() -> None:
        data = load_answer()
        assert data.get("checksum") == 82, f"got {data.get('checksum')!r}"

    check("emitted_events_exact", c1)
    check("checksum_exact", c2)
    out_file.write_text(json.dumps({"passed": passed, "total": 2, "details": details}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
