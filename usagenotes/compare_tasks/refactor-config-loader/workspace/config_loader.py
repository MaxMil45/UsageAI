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


def load_config(
    base: dict[str, Any] | None = None,
    profile: dict[str, Any] | None = None,
    local: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Merge config sources with precedence: env > local > profile > base."""
    cfg: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8080,
        "debug": False,
        "workers": 1,
        "prefix": "",
        "retries": 0,
    }
    if base is not None:
        if "host" in base and base["host"] is not None:
            cfg["host"] = str(base["host"])
        if "port" in base and base["port"] is not None:
            cfg["port"] = _parse_int(base["port"], "port", 1)
        if "debug" in base and base["debug"] is not None:
            cfg["debug"] = _parse_bool(base["debug"], "debug")
        if "workers" in base and base["workers"] is not None:
            cfg["workers"] = _parse_int(base["workers"], "workers", 1)
        if "prefix" in base and base["prefix"] is not None:
            cfg["prefix"] = str(base["prefix"])
        if "retries" in base and base["retries"] is not None:
            cfg["retries"] = _parse_int(base["retries"], "retries", 0)
    if profile is not None:
        if "host" in profile and profile["host"] is not None:
            cfg["host"] = str(profile["host"])
        if "port" in profile and profile["port"] is not None:
            cfg["port"] = _parse_int(profile["port"], "port", 1)
        if "debug" in profile and profile["debug"] is not None:
            cfg["debug"] = _parse_bool(profile["debug"], "debug")
        if "workers" in profile and profile["workers"] is not None:
            cfg["workers"] = _parse_int(profile["workers"], "workers", 1)
        if "prefix" in profile and profile["prefix"] is not None:
            cfg["prefix"] = str(profile["prefix"])
        if "retries" in profile and profile["retries"] is not None:
            cfg["retries"] = _parse_int(profile["retries"], "retries", 0)
    if local is not None:
        if "host" in local and local["host"] is not None:
            cfg["host"] = str(local["host"])
        if "port" in local and local["port"] is not None:
            cfg["port"] = _parse_int(local["port"], "port", 1)
        if "debug" in local and local["debug"] is not None:
            cfg["debug"] = _parse_bool(local["debug"], "debug")
        if "workers" in local and local["workers"] is not None:
            cfg["workers"] = _parse_int(local["workers"], "workers", 1)
        if "prefix" in local and local["prefix"] is not None:
            cfg["prefix"] = str(local["prefix"])
        if "retries" in local and local["retries"] is not None:
            cfg["retries"] = _parse_int(local["retries"], "retries", 0)
    if env is not None:
        if "APP_HOST" in env and env["APP_HOST"] is not None:
            cfg["host"] = str(env["APP_HOST"])
        if "APP_PORT" in env and env["APP_PORT"] is not None:
            cfg["port"] = _parse_int(env["APP_PORT"], "port", 1)
        if "APP_DEBUG" in env and env["APP_DEBUG"] is not None:
            cfg["debug"] = _parse_bool(env["APP_DEBUG"], "debug")
        if "APP_WORKERS" in env and env["APP_WORKERS"] is not None:
            cfg["workers"] = _parse_int(env["APP_WORKERS"], "workers", 1)
        if "APP_PREFIX" in env and env["APP_PREFIX"] is not None:
            cfg["prefix"] = str(env["APP_PREFIX"])
        if "APP_RETRIES" in env and env["APP_RETRIES"] is not None:
            cfg["retries"] = _parse_int(env["APP_RETRIES"], "retries", 0)
    return cfg
