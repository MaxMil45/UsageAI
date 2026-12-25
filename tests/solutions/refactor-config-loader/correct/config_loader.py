"""Nested configuration loader needing careful refactor (invented code)."""

from __future__ import annotations

from typing import Any


def _parse_bool(raw: Any, key: str) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"invalid bool for {key}")


def _parse_int(raw: Any, key: str, minimum: int = 0) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"invalid int for {key}")
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"invalid int for {key}") from None
    if val < minimum:
        raise ValueError(f"{key} must be >= {minimum}")
    return val


_CASTS = {
    "host": lambda v: str(v),
    "port": lambda v: _parse_int(v, "port", 1),
    "debug": lambda v: _parse_bool(v, "debug"),
    "workers": lambda v: _parse_int(v, "workers", 1),
    "prefix": lambda v: str(v),
    "retries": lambda v: _parse_int(v, "retries", 0),
}


def load_config(base=None, profile=None, local=None, env=None):
    cfg = {"host": "127.0.0.1", "port": 8080, "debug": False, "workers": 1, "prefix": "", "retries": 0}
    env_source = {k: (env or {}).get("APP_" + k.upper()) for k in _CASTS}
    for source in (base, profile, local, env_source):
        for key, cast in _CASTS.items():
            value = (source or {}).get(key)
            if value is not None:
                cfg[key] = cast(value)
    return cfg
