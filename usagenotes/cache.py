"""Incremental file cache keyed by file path, size, and modified time."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

CACHE_SCHEMA_VERSION = 8  # Recompute labels and word counts after quoted-value redaction.


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    atomic_write_text(path, text)


def load_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.exists():
        return {"schema": CACHE_SCHEMA_VERSION, "files": {}}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": CACHE_SCHEMA_VERSION, "files": {}}
    if not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA_VERSION:
        return {"schema": CACHE_SCHEMA_VERSION, "files": {}}
    if not isinstance(data.get("files"), dict):
        data["files"] = {}
    return data


def save_cache(cache_path: Path, cache: dict[str, Any]) -> None:
    cache["schema"] = CACHE_SCHEMA_VERSION
    atomic_write_json(cache_path, cache)


def file_signature(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (os.path.normcase(os.path.abspath(str(path))), st.st_size, st.st_mtime_ns)


def get_cached_entry(cache: dict[str, Any], path: Path) -> tuple[dict[str, Any] | None, tuple[str, int, int] | None]:
    sig = file_signature(path)
    if sig is None:
        return None, None
    key, size, mtime_ns = sig
    entry = cache["files"].get(key)
    if (
        isinstance(entry, dict)
        and entry.get("size") == size
        and entry.get("mtime_ns") == mtime_ns
        and "data" in entry
    ):
        return entry["data"], sig
    return None, sig


def put_cached_entry(cache: dict[str, Any], sig: tuple[str, int, int], data: dict[str, Any]) -> None:
    key, size, mtime_ns = sig
    cache["files"][key] = {
        "size": size,
        "mtime_ns": mtime_ns,
        "data": data,
    }


def prune_cache(cache: dict[str, Any], live_keys: set[str]) -> None:
    stale = [k for k in cache["files"] if k not in live_keys]
    for k in stale:
        del cache["files"][k]
