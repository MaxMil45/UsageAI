"""Claude Code status line command: record session/weekly limits and print one short line.

Reads Claude Code's status line JSON payload from standard input (see
https://code.claude.com/docs/en/statusline). Saves only percentages, reset times,
and the reading time into `data/readings.jsonl` through `record_readings`.

Never scans logs, never modifies Claude settings, and never prints a traceback.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:
    import sys as _sys
    from pathlib import Path as _Path

    _sys.path.insert(0, str(_Path(__file__).resolve().parent.parent))

import argparse
import datetime as dt
import json
import math
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any

from usagenotes.readings import _AUTO, SAME_HIT, record_readings

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
MAX_STDIN_BYTES = 1_048_576
MIN_PCT_CHANGE = 0.5  # ignore sub-0.5 percentage point jitter so readings.jsonl stays compact
STALE_PCT = 1.0  # more than rounding between sources: an old number sent again
LOCK_TIMEOUT = 0.15  # keep status line responsive even under heavy contention
LOCK_STALE = 5.0  # treat an older lock file as abandoned
NO_LIMITS_LINE = "No Claude limits yet"

_PLAIN_PATH = re.compile(r"[\w:/.\-]+")

_WINDOWS = (
    ("session", "five_hour"),
    ("week", "seven_day"),
)


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def _fmt_pct(value: float) -> str:
    rounded = round(value, 1)
    return f"{int(rounded)}" if rounded == int(rounded) else f"{rounded:.1f}"


def _fmt_clock(ts: int, *, include_day: bool = False) -> str | None:
    try:
        stamp = dt.datetime.fromtimestamp(ts)
    except (OSError, OverflowError, ValueError):
        return None
    return stamp.strftime("%a %H:%M" if include_day else "%H:%M")


def _parse_now(raw: str | None) -> float:
    if not raw:
        return time.time()
    try:
        return float(raw)
    except ValueError:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()


def parse_statusline_reading(raw: bytes | str, now: float) -> dict[str, Any] | None:
    """Extract only Claude rate-limit percentages, reset times, and `now`.

    Ignores every other field in the payload (paths, session ids, costs, models).
    """
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="replace")
    else:
        text = raw
    if not text or not text.strip():
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    limits = payload.get("rate_limits")
    if not isinstance(limits, dict):
        return None

    reading: dict[str, Any] = {"provider": "claude", "at": float(now), "source": "statusline"}
    for key, field in _WINDOWS:
        window = limits.get(field)
        if not isinstance(window, dict):
            continue
        used = _as_finite_float(window.get("used_percentage"))
        if used is None or not 0.0 <= used <= 1000.0:
            continue
        reset_raw = _as_finite_float(window.get("resets_at"))
        reset: int | None = None
        if reset_raw is not None and 0 < reset_raw <= 4_102_444_800:  # up to year 2100
            reset = int(reset_raw)
            if reset <= now:
                continue  # this window has already ended
        reading[f"{key}_left"] = round(max(0.0, 100.0 - used), 1)
        if reset is not None:
            reading[f"{key}_resets_at"] = reset

    if "session_left" not in reading and "week_left" not in reading:
        return None
    return reading


def format_statusline(reading: dict[str, Any] | None) -> str:
    """Return one short ASCII line describing the reading."""
    if not reading:
        return NO_LIMITS_LINE
    parts: list[str] = []
    has_session = reading.get("session_left") is not None
    if has_session:
        used = max(0.0, min(100.0, 100.0 - float(reading["session_left"])))
        piece = f"Session {_fmt_pct(used)}% used"
        reset = reading.get("session_resets_at")
        clock = _fmt_clock(int(reset)) if isinstance(reset, (int, float)) and not isinstance(reset, bool) else None
        if clock:
            piece += f", resets {clock}"
        parts.append(piece)
    if reading.get("week_left") is not None:
        used = max(0.0, min(100.0, 100.0 - float(reading["week_left"])))
        piece = f"Week {_fmt_pct(used)}% used"
        if not has_session:
            reset = reading.get("week_resets_at")
            clock = (
                _fmt_clock(int(reset), include_day=True)
                if isinstance(reset, (int, float)) and not isinstance(reset, bool)
                else None
            )
            if clock:
                piece += f", resets {clock}"
        parts.append(piece)
    return " | ".join(parts) if parts else NO_LIMITS_LINE


def _load_existing_readings(path: Path) -> list[dict[str, Any]]:
    """Load valid readings, letting OSError propagate when the file is locked."""
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(obj, dict)
            and obj.get("provider")
            and isinstance(obj.get("at"), (int, float))
            and not isinstance(obj.get("at"), bool)
            and math.isfinite(obj["at"])
        ):
            out.append(obj)
    return out


def _is_stale(existing: list[dict[str, Any]], new: dict[str, Any]) -> bool:
    """True when a window that has not ended shows less used than already recorded.

    An idle Claude Code window sends its old limits again, for example when its permission
    mode changes. Use never falls before the reset, so those numbers are out of date.
    """
    for key in ("session", "week"):
        n_left = _as_finite_float(new.get(f"{key}_left"))
        n_res = _as_finite_float(new.get(f"{key}_resets_at"))
        if n_left is None or n_res is None:
            continue
        for old in existing:
            if old.get("provider") != "claude" or old.get("source") not in _AUTO or old["at"] > new["at"]:
                continue
            o_left = _as_finite_float(old.get(f"{key}_left"))
            o_res = _as_finite_float(old.get(f"{key}_resets_at"))
            if o_left is None or o_res is None or abs(n_res - o_res) >= SAME_HIT:
                continue
            if n_left - o_left > STALE_PCT:
                return True
    return False


def _meaningful_change(existing: list[dict[str, Any]], new: dict[str, Any]) -> bool:
    """True when `new` differs meaningfully from the latest automatic Claude reading <= new['at']."""
    candidates = [
        r
        for r in existing
        if r.get("provider") == "claude"
        and r.get("source") in _AUTO
        and r["at"] <= new["at"]
    ]
    if not candidates:
        return True
    old = max(candidates, key=lambda r: r["at"])
    for key in ("session", "week"):
        n_left = _as_finite_float(new.get(f"{key}_left"))
        if n_left is None:
            continue
        o_left = _as_finite_float(old.get(f"{key}_left"))
        if o_left is None:
            return True
        if abs(n_left - o_left) >= MIN_PCT_CHANGE:
            return True
        n_res = _as_finite_float(new.get(f"{key}_resets_at"))
        o_res = _as_finite_float(old.get(f"{key}_resets_at"))
        if (n_res is None) != (o_res is None):
            return True
        if n_res is not None and o_res is not None and abs(n_res - o_res) >= SAME_HIT:
            return True
    return False


class _FileLock:
    """Lightweight exclusive lock file so concurrent Claude Code windows do not overwrite each other."""

    def __init__(self, path: Path, timeout: float = LOCK_TIMEOUT, stale: float = LOCK_STALE) -> None:
        self.path = path
        self.timeout = timeout
        self.stale = stale
        self._fd: int | None = None

    def acquire(self) -> bool:
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                return True
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                    if age > self.stale:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.005)
            except OSError:
                return False

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_: Any) -> None:
        self.release()


def _try_save_reading(data_dir: Path, reading: dict[str, Any]) -> bool:
    """Save `reading` safely. Returns True if written, False if skipped or unavailable."""
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    readings_path = data_dir / "readings.jsonl"
    lock_path = data_dir / "readings.jsonl.lock"
    try:
        with _FileLock(lock_path) as locked:
            if not locked:
                return False
            existing = _load_existing_readings(readings_path)
            if _is_stale(existing, reading) or not _meaningful_change(existing, reading):
                return False
            record_readings(data_dir, "claude", [reading], [], existing_readings=existing)
            return True
    except (OSError, ValueError, TypeError):
        return False


def build_statusline_command(python_exe: str | None = None, script_path: Path | None = None) -> str:
    """Return a shell-safe command that works from any working directory and with spaces."""
    exe = python_exe or sys.executable
    script = script_path or Path(__file__).resolve()
    if os.name == "nt":
        parts = [Path(exe).as_posix(), script.as_posix()]
        # Without Git Bash, Claude Code uses PowerShell, which does not run a quoted program path.
        return " ".join(p if _PLAIN_PATH.fullmatch(p) else f'"{p}"' for p in parts)
    return f"{shlex.quote(exe)} {shlex.quote(str(script))}"


def _read_existing_statusline(settings_path: Path) -> tuple[str | None, str | None]:
    """Return (existing_command, error_note) without modifying settings_path."""
    if not settings_path.exists():
        return None, None
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"Could not read {settings_path} as JSON."
    if not isinstance(data, dict):
        return None, f"{settings_path} does not contain a JSON object."
    sl = data.get("statusLine")
    if isinstance(sl, dict) and sl.get("command"):
        return str(sl["command"]), None
    if sl:
        return json.dumps(sl), None
    return None, None


def _setup_text(settings_path: Path, data_dir: Path | None = None) -> str:
    command = build_statusline_command()
    if data_dir is not None and data_dir.resolve() != (DEFAULT_ROOT / "data").resolve():
        data_arg = f'"{data_dir.resolve().as_posix()}"' if os.name == "nt" else shlex.quote(str(data_dir.resolve()))
        command = f"{command} --data-dir {data_arg}"
    snippet = json.dumps({"statusLine": {"type": "command", "command": command}}, indent=2)
    existing, err = _read_existing_statusline(settings_path)

    lines = [
        "UsageNotes did not change any settings file.",
        f"Paste this into {settings_path} (merge the \"statusLine\" key if the file already exists):",
        "",
        snippet,
        "",
        "Requires Claude Code v2.1.80 or newer. Limits appear after the first reply of a session",
        "on Claude Pro, Max, or Ultra plans (not plain API-key billing).",
    ]
    if os.name == "nt" and command.startswith('"'):
        lines.extend(["", "Without Git Bash, Claude Code uses PowerShell: put \"& \" (and, space) before the command."])
    if err:
        lines.extend(["", f"Note: {err}"])
    elif existing is not None:
        wrapper_path = settings_path.parent / "statusline-with-usagenotes.py"
        wrapper_cmd = build_statusline_command(script_path=wrapper_path)
        wrapper_snippet = "\n".join(
            [
                "import subprocess, sys",
                "raw = sys.stdin.buffer.read()",
                f"prev = subprocess.run({existing!r}, input=raw, shell=True)",
                "try:",
                f"    subprocess.run([{Path(sys.executable).as_posix()!r}, {Path(__file__).resolve().as_posix()!r}, '--quiet'], input=raw, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)",
                "except Exception:",
                "    pass",
                "raise SystemExit(prev.returncode)",
            ]
        )
        lines.extend(
            [
                "",
                f"Existing statusLine found in {settings_path}:",
                f"  {existing}",
                "",
                "Claude Code only runs one statusLine command. To keep both:",
                "- Option 1 (simplest if you already have a script): inside your existing script,",
                "  pipe the same stdin JSON to this command with --quiet so it records silently:",
                f"    {command} --quiet",
                f"- Option 2 (wrapper script): save the lines below to {wrapper_path}",
                f"  and set statusLine.command to: {wrapper_cmd}",
                "",
                wrapper_snippet,
            ]
        )
    return "\n".join(lines)


def _read_stdin_bytes() -> bytes:
    stream = getattr(sys.stdin, "buffer", None)
    if stream is not None:
        return stream.read(MAX_STDIN_BYTES)
    data = sys.stdin.read(MAX_STDIN_BYTES)
    return data.encode("utf-8", errors="replace") if isinstance(data, str) else b""


def _print_line(text: str) -> None:
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(
            prog="python -m usagenotes statusline",
            description="Record Claude Code status line rate limits and print one short line.",
        )
        parser.add_argument("--setup", action="store_true", help="Print the settings snippet without changing any file")
        parser.add_argument("--quiet", action="store_true", help="Record limits silently without printing anything")
        parser.add_argument("--data-dir", type=Path, default=DEFAULT_ROOT / "data")
        parser.add_argument("--settings", type=Path, default=Path.home() / ".claude" / "settings.json", help=argparse.SUPPRESS)
        parser.add_argument("--now", default=None, help=argparse.SUPPRESS)
        args = parser.parse_args(argv)

        if args.setup:
            _print_line(_setup_text(args.settings, args.data_dir))
            return 0

        now = _parse_now(args.now)
        raw = _read_stdin_bytes()
        reading = parse_statusline_reading(raw, now)
        if reading is not None:
            _try_save_reading(args.data_dir, reading)
        if not args.quiet:
            _print_line(format_statusline(reading))
        return 0
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    except Exception:
        # Never print a traceback or break Claude Code's status line.
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
