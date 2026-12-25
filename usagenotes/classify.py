"""Kind-of-work classification rules for AI turns."""

from __future__ import annotations

import re

KINDS = (
    "building",
    "reading",
    "testing",
    "chat history read again",
    "other",
)

KIND_RULES: list[tuple[str, str]] = [
    (
        "chat history read again",
        "The share of weighted usage spent re-reading cached conversation history (cache read tokens).",
    ),
    (
        "building",
        "New work (input, cache write, output) on turns that edit/write files, patch code, commit, or run build commands.",
    ),
    (
        "testing",
        "New work on turns that run tests, typechecks, or linters without editing files in the same turn.",
    ),
    (
        "reading",
        "New work on turns that only read, search, list files, or check git status/diff/log.",
    ),
    (
        "other",
        "New work on turns with no tool calls (planning/replies) or other tools such as agents and MCP calls.",
    ),
]

_BUILD_TOOLS = frozenset(
    {
        "write", "edit", "multiedit", "notebookedit", "write_file", "edit_file",
        "apply_patch", "create_file", "replace_file_content",
    }
)
_READ_TOOLS = frozenset(
    {
        "read", "grep", "glob", "ls", "read_file", "websearch", "webfetch",
        "search_web", "toolsearch", "list_resources", "read_resource",
    }
)
_SHELL_TOOLS = frozenset(
    {"bash", "powershell", "run_command", "shell", "exec_command", "shell_command"}
)

_TEST_CMD_RE = re.compile(
    r"\b(?:pytest|unittest|cargo\s+test|npm\s+test|pnpm\s+test|yarn\s+test|bun\s+test|"
    r"vitest|jest|mocha|go\s+test|dotnet\s+test|mvn\s+test|gradle\s+test|"
    r"ruff|eslint|mypy|flake8|tsc\b|clippy|typecheck|lint)\b",
    re.IGNORECASE,
)
_BUILD_CMD_RE = re.compile(
    r"\b(?:git\s+(?:commit|push|merge|rebase|cherry-pick|am|apply)|"
    r"cargo\s+build|npm\s+run\s+build|pnpm\s+build|yarn\s+build|make\b|cmake\b|"
    r"dotnet\s+build|go\s+build|pip\s+install|npm\s+install|new-item|set-content|"
    r"add-content|out-file|sed\s+-i|write_file|edit_file)\b",
    re.IGNORECASE,
)
_READ_CMD_RE = re.compile(
    r"\b(?:get-content|get-childitem|select-string|test-path|cat\b|type\b|ls\b|dir\b|"
    r"head\b|tail\b|grep\b|rg\b|find\b|wc\b|git\s+(?:status|diff|log|show|branch)|"
    r"gh\s+(?:pr\s+(?:view|list|diff|checks)|issue\s+(?:view|list)|repo\s+list))\b",
    re.IGNORECASE,
)


def classify_turn(tool_uses: list[tuple[str, str]]) -> str:
    """Classify a turn's non-cache work from (tool_name, command_preview) pairs.

    Priority when a single turn mixes tools: building > testing > reading > other.
    """
    if not tool_uses:
        return "other"
    saw_build = False
    saw_test = False
    saw_read = False
    for raw_name, cmd in tool_uses:
        name = (raw_name or "").strip().lower()
        if name in _BUILD_TOOLS:
            saw_build = True
        elif name in _READ_TOOLS:
            saw_read = True
        elif name in _SHELL_TOOLS:
            text = cmd or ""
            if _BUILD_CMD_RE.search(text):
                saw_build = True
            elif _TEST_CMD_RE.search(text):
                saw_test = True
            elif _READ_CMD_RE.search(text):
                saw_read = True
        elif "apply_patch" in name or "edit" in name or "write" in name:
            saw_build = True
        elif "search" in name or "read" in name or "list" in name:
            saw_read = True
    if saw_build:
        return "building"
    if saw_test:
        return "testing"
    if saw_read:
        return "reading"
    return "other"
