"""Strict privacy and sanitization helpers.

Never stores whole messages. Drops anything that looks like a secret,
email address, URL, file path, UUID, hash, or long number.
"""

from __future__ import annotations

import collections
import re

# Patterns removed before counting words or showing short labels.
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|\\\\)[^\s\"'<>|]+")
_UNIX_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s\"'(]))(?:/[A-Za-z0-9._\-]+){2,}/?")
_REL_PATH_RE = re.compile(r"\b[A-Za-z0-9._\-]+(?:/[A-Za-z0-9._\-]+){2,}\b")
_FILE_NAME_RE = re.compile(
    r"\b[A-Za-z0-9_\-]+\.(?:py|pyw|js|jsx|ts|tsx|mjs|cjs|rs|go|java|kt|cs|cpp|c|h|hpp|"
    r"json|jsonl|yaml|yml|toml|ini|cfg|env|md|txt|csv|tsv|sql|sqlite|db|html|htm|css|"
    r"scss|xml|svg|png|jpg|jpeg|webp|gif|pdf|cmd|bat|ps1|sh|lock|log|zip|gz|exe|dll)\b",
    re.IGNORECASE,
)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]*\b")
_SECRET_PREFIX_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{10,}|gho_[A-Za-z0-9]{10,}|"
    r"github_pat_[A-Za-z0-9_]{10,}|AKIA[0-9A-Z]{12,}|AIza[0-9A-Za-z_\-]{16,}|"
    r"xox[baprs]-[A-Za-z0-9\-]{10,}|pk_live_[A-Za-z0-9]{10,}|rk_live_[A-Za-z0-9]{10,})\b",
    re.IGNORECASE,
)
_SECRET_KV_RE = re.compile(
    r"\b(?:password|passwd|secret|token|api[_\-]?key|access[_\-]?key|private[_\-]?key|"
    r"""authorization|bearer|cookie|session[_\-]?id)["']?\s*[:=]\s*"""
    # Consume quoted values before token-level filters can split them.
    # A truncated quote is private through the end of its line.
    r"""(?:"(?:\\.|[^"\\\r\n])*"?|'(?:\\.|[^'\\\r\n])*'?|(?:basic|bearer)\s+\S+|\S+)""",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\bbearer\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_LONG_NUM_RE = re.compile(r"\b\d{4,}\b")
_ANY_NUM_RE = re.compile(r"\b\d+\b")
_LONG_HEX_RE = re.compile(r"\b(?=[A-Fa-f0-9]{12,}\b)(?=.*\d)[A-Fa-f0-9]+\b")
_LONG_OPAQUE_RE = re.compile(r"\b[A-Za-z0-9+/=_\-]{24,}\b")
_XML_BLOCK_RE = re.compile(r"<([a-zA-Z0-9_\-]+)>.*?</\1>", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WORD_RE = re.compile(r"[a-z][a-z'-]{2,23}")

_SCRATCH_HEX_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
_SCRATCH_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-.*-[0-9a-f]{8}$", re.IGNORECASE)
_WIN_PATH_EXTRACT_RE = re.compile(r"(?:[A-Za-z]:[\\/])[^\s\"'<>|,;)\]]+")
_GENERIC_DIRS = frozenset(
    {
        "users", "home", "appdata", "local", "roaming", "temp", "tmp", "scratch",
        "no project", "unknown", "workspace", "workspaces", "worktree", "worktrees",
        "repo", "repos", "projects", "program files", "program files (x86)", "windows",
        "system32", "desktop", "documents", "downloads", ".t3", ".claude", ".codex",
        ".gemini", ".git", ".github", ".worktrees", ".cache", "userdata", "providers",
        "node_modules", "target", "dist", "build", "src", "tests", "test", "docs",
        "bin", "lib", "orchestrator", "antigravity", "conversations", "sessions",
        "archived_sessions", "github", "workflows", "scripts", "tools", "cli",
    }
)

# Common boilerplate terms from fixed orchestrator briefs & templates.
BRIEF_BOILERPLATE_WORDS = frozenset(
    {
        "subagent", "sub-agent", "subagents", "orchestrator", "orchestration",
        "handover", "worktree", "worktrees", "co-author", "coauthor", "author",
        "credit", "credits", "noreply", "commit", "commits", "committed",
        "branch", "branches", "main", "origin", "push", "pushed", "merge", "merged",
        "pull", "request", "prs", "check", "checks", "green", "sha", "head",
        "final", "plain", "short", "reply", "report", "report's", "rules", "rule",
        "brief", "turn", "thread", "threads", "job", "jobs", "run", "runs",
        "light", "clean", "cleanup", "delete", "deleted", "cargo", "file", "files",
        "line", "lines", "diff", "read", "code", "project", "projects", "change",
        "changes", "changed", "fix", "fixed", "fixes", "add", "added", "update",
        "updated", "keep", "kept", "leave", "left", "never", "always", "without",
        "inside", "outside", "before", "after", "first", "last", "next", "end",
        "start", "stop", "send", "sent", "pass", "passed", "fail", "failed",
        "test", "tests", "testing", "build", "builds", "user", "user's", "they",
        "them", "their", "ask", "asked", "wait", "waiting", "message", "messages",
        "existing", "small", "big", "real", "local", "github", "repo", "repos",
        "repository", "repositories", "status", "log", "logs", "queue", "memory",
        "ram", "free", "model", "models", "claude", "codex", "gemini", "chatgpt",
        "antigravity", "provider", "settings", "data", "private", "public", "secret",
        "secrets", "name", "names", "words", "word", "note", "notes", "entry",
        "entries", "page", "open", "opened", "close", "closed", "show", "shown",
        "hide", "hidden", "found", "find", "list", "count", "counts", "number",
        "numbers", "time", "times", "date", "dated", "day", "days", "hour", "hours",
        "part", "parts", "step", "steps", "item", "items", "task", "tasks",
        "version", "versions", "folder", "folders", "path", "paths", "command",
        "commands", "script", "scripts", "tool", "tools", "work", "working",
        "result", "results", "output", "input", "value", "error", "errors",
        "thing", "things", "way", "right", "wrong", "good", "better", "best",
        "worst", "worth", "say", "said", "says", "tell", "told", "give", "given",
        "take", "taken", "come", "came", "goes", "gone", "back", "still", "even",
        "already", "since", "until", "while", "during", "through", "across",
        "within", "around", "against", "along", "every", "other", "another",
        "either", "neither", "both", "many", "much", "most", "more", "less",
        "least", "enough", "whole", "entire", "single", "exact", "clearly",
        "plainly", "actually", "probably", "instead", "otherwise", "please",
    }
)

STOPWORDS = frozenset(
    {
        "the", "and", "for", "that", "this", "with", "from", "have", "has", "had",
        "was", "were", "are", "but", "not", "you", "your", "can", "could", "will",
        "would", "should", "all", "any", "one", "two", "out", "into", "over", "then",
        "than", "them", "they", "their", "there", "here", "when", "what", "which",
        "who", "how", "why", "where", "also", "just", "more", "some", "such", "only",
        "its", "our", "use", "used", "using", "make", "made", "get", "got", "let",
        "may", "might", "must", "now", "new", "old", "don", "doesn", "didn", "isn",
        "wasn", "aren", "won", "can't", "don't", "it's", "that's", "we're", "you're",
        "been", "being", "about", "after", "before", "between", "under", "again",
        "each", "very", "own", "same", "off", "too", "both", "few", "yes", "via",
        "per", "etc", "like", "need", "want", "please", "thanks", "okay", "sure",
        "see", "look", "try", "run", "did", "does", "done", "doing", "say", "said",
        "let's", "i'm", "i've", "i'll", "i'd", "we've", "we'll", "we'd", "you've",
        "you'll", "you'd", "they'll", "they're", "they've", "it'll", "that'll",
        "there's", "what's", "here's", "haven't", "hasn't", "hadn't", "wouldn't",
        "couldn't", "shouldn't", "didn't", "doesn't", "won't", "isn't", "wasn't",
        "weren't", "aren't",
    }
)

# Strings that look like injected harness instructions rather than user requests.
_NOISE_PREFIXES = (
    "<environment_context>",
    "<permissions",
    "<collaboration_mode>",
    "# agents.md instructions",
    "this session is being continued from a previous conversation",
    "<command-name>",
    "<local-command-",
    "<system-reminder>",
)


def is_scratch_project(name: str | None) -> bool:
    """Return True if a folder/project label is a T3 scratch id or generic placeholder."""
    if not name:
        return True
    s = str(name).strip().lower()
    if not s or s in _GENERIC_DIRS:
        return True
    if _SCRATCH_HEX_RE.match(s):
        return True
    if _SCRATCH_DATE_RE.match(s):
        return True
    # Catch dated T3 scratch directories like 2026-12-25-some-prompt-abcd1234
    return s.startswith("20") and len(s) >= 20 and s[4] == "-" and s[7] == "-"


def looks_like_secret(word: str) -> bool:
    """Return True if an isolated token still looks sensitive or opaque."""
    if len(word) >= 24:
        return True
    if _SECRET_PREFIX_RE.search(word):
        return True
    if _JWT_RE.search(word):
        return True
    return sum(ch.isdigit() for ch in word) >= 4


def strip_sensitive(text: str) -> str:
    """Remove secrets, emails, URLs, paths, UUIDs, hashes, and long numbers."""
    if not text:
        return ""
    out = _SECRET_KV_RE.sub(" ", text)
    out = _JWT_RE.sub(" ", out)
    out = _SECRET_PREFIX_RE.sub(" ", out)
    out = _BEARER_RE.sub(" ", out)
    out = _EMAIL_RE.sub(" ", out)
    out = _URL_RE.sub(" ", out)
    out = _WIN_PATH_RE.sub(" ", out)
    out = _UNIX_PATH_RE.sub(" ", out)
    out = _REL_PATH_RE.sub(" ", out)
    out = _FILE_NAME_RE.sub(" ", out)
    out = _UUID_RE.sub(" ", out)
    out = _LONG_HEX_RE.sub(" ", out)
    out = _LONG_OPAQUE_RE.sub(" ", out)
    return _LONG_NUM_RE.sub(" ", out)


def is_injected_noise(text: str) -> bool:
    stripped = text.strip().lower()
    if not stripped:
        return True
    return any(stripped.startswith(prefix) for prefix in _NOISE_PREFIXES)


def extract_word_counts(text: str) -> dict[str, int]:
    """Return sanitized lowercase word counts for a prompt (never raw text)."""
    if not text or is_injected_noise(text):
        return {}
    cleaned = _XML_BLOCK_RE.sub(" ", text)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = strip_sensitive(cleaned)
    cleaned = _ANY_NUM_RE.sub(" ", cleaned)
    counts: collections.Counter[str] = collections.Counter()
    for raw in _WORD_RE.findall(cleaned.lower()):
        word = raw.strip("'-")
        if len(word) < 3 or len(word) > 24:
            continue
        if word in STOPWORDS or looks_like_secret(word):
            continue
        if not any(ch in "aeiouy" for ch in word):
            continue
        counts[word] += 1
    return dict(counts)


def sanitize_label(text: str | None, fallback: str = "untitled", max_len: int = 64) -> str:
    """Keep a short safe label (for thread titles or project names)."""
    if not text:
        return fallback
    cleaned = strip_sensitive(str(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_:/\\")
    if not cleaned:
        return fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def project_name_from_cwd(cwd: str | None) -> str:
    """Extract a safe project basename from a working directory path.

    Returns 'unknown' for T3 scratch folders or generic directories.
    """
    if not cwd:
        return "unknown"
    norm = str(cwd).replace("\\", "/").rstrip("/")
    if not norm:
        return "unknown"
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return "unknown"
    low = [p.lower() for p in parts]
    # Anything under .t3/scratch or .t3/worktrees maps via parent repo or unknown.
    for marker in (".worktrees", "worktrees"):
        if marker in low:
            idx = low.index(marker)
            if idx >= 1:
                cand = parts[idx - 1]
                if not is_scratch_project(cand):
                    return sanitize_label(cand, fallback="unknown", max_len=40)
    if ".t3" in low and "scratch" in low:
        return "unknown"
    cand = parts[-1]
    if is_scratch_project(cand):
        return "unknown"
    return sanitize_label(cand, fallback="unknown", max_len=40)


def extract_dir_segments_from_path(raw_path: str | None) -> list[str]:
    """Return safe non-generic directory segments from a path (never home/username/scratch).

    These are matched at runtime against known repository names from T3 Code and GitHub,
    so parent container folders and tool install paths are ignored.
    """
    if not raw_path:
        return []
    norm = str(raw_path).replace("\\", "/").strip(" \"'`")
    low_norm = norm.lower()
    if not norm or ".t3/scratch" in low_norm or "appdata/" in low_norm or "program files" in low_norm:
        return []
    parts = [p for p in norm.split("/") if p and ":" not in p]
    if not parts:
        return []
    low = [p.lower() for p in parts]
    # Skip internal config dirs.
    for hidden in (".claude", ".codex", ".gemini", ".t3"):
        if hidden in low:
            return []
    start = 0
    if "users" in low:
        # Skip Users/<username> so personal usernames are never cached or matched.
        start = low.index("users") + 2
    elif norm.startswith("/home/"):
        start = 2
    segs: list[str] = []
    # Exclude trailing filename if it looks like a file with extension.
    end = len(parts)
    if end > start and re.search(r"\.[a-z0-9]{1,6}$", parts[-1].lower()):
        end -= 1
    for p in parts[start:end]:
        pl = p.lower()
        if pl in _GENERIC_DIRS or p.startswith(".") or is_scratch_project(p):
            continue
        if len(p) >= 3 and len(p) <= 48:
            segs.append(p)
    return segs


def extract_repo_candidates_from_path(raw_path: str | None) -> str | None:
    """Map a concrete file/folder path to its top-level repo folder name, or None."""
    if not raw_path:
        return None
    norm = str(raw_path).replace("\\", "/").strip(" \"'`")
    if not norm or ".t3/scratch" in norm.lower() or "appdata/" in norm.lower():
        return None
    parts = [p for p in norm.split("/") if p and ":" not in p]
    if not parts:
        return None
    low = [p.lower() for p in parts]
    # Map worktrees back to the repo they belong to.
    for marker in (".worktrees", "worktrees"):
        if marker in low:
            idx = low.index(marker)
            if idx >= 1:
                cand = parts[idx - 1]
                if not is_scratch_project(cand):
                    return cand
    # Skip .claude / .codex / .gemini / .t3 internal paths.
    for hidden in (".claude", ".codex", ".gemini", ".t3"):
        if hidden in low:
            return None
    # Common Windows layout: C:/Users/<user>/<RepoName>/...
    if "users" in low:
        uidx = low.index("users")
        if len(parts) > uidx + 2:
            cand = parts[uidx + 2]
            if not is_scratch_project(cand) and not cand.startswith("."):
                return cand
    # Linux layout: /home/<user>/<RepoName>/...
    if norm.startswith("/home/"):
        parts = parts[2:]
    # Otherwise check leading non-generic folder (e.g. C:/Demo/Alpha/src/foo.py -> Alpha)
    if len(parts) >= 2:
        for cand in parts[:-1]:
            if cand.lower() in _GENERIC_DIRS or cand.startswith("."):
                continue
            if not is_scratch_project(cand) and not re.search(r"\.[a-z0-9]{1,5}$", cand.lower()):
                return cand
    return None


def extract_paths_from_text(text: str | None) -> list[str]:
    """Return Windows paths found in a tool command or input string."""
    if not text:
        return []
    return _WIN_PATH_EXTRACT_RE.findall(str(text))


def project_name_from_encoded_dir(dirname: str) -> str:
    """Best-effort project name from Claude's encoded folder name (e.g. C--Users-x-Repo)."""
    if not dirname:
        return "unknown"
    tail = dirname.split("--")[-1] if "--" in dirname else dirname
    if "-scratch-" in tail.lower() or "t3-scratch" in tail.lower():
        return "unknown"
    parts = [p for p in tail.split("-") if p]
    if not parts:
        return "unknown"
    cand = parts[-1]
    if is_scratch_project(cand):
        return "unknown"
    return sanitize_label(cand, fallback="unknown", max_len=40)
