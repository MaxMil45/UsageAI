"""Hidden checks for trace-machine."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from _checklib import raises, run


def answer(ws):
    data = json.loads((ws / "ANSWER.json").read_text(encoding="utf-8-sig"))
    assert data == {'state': 'idle', 'accepted': 4}, data


run(answer)
