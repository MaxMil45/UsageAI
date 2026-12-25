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
    r"authorization|bearer|cookie|session[_\-]?id)\s*[:=]\s*\S+",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"\bbearer\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_LONG_NUM_RE = re.compile(r"\b\d{4,}\b")
_LONG_HEX_RE = re.compile(r"\b(?=[A-Fa-f0-9]{12,}\b)(?=.*\d)[A-Fa-f0-9]+\b")
_LONG_OPAQUE_RE = re.compile(r"\b[A-Za-z0-9+/=_\-]{24,}\b")
_XML_BLOCK_RE = re.compile(r"<([a-zA-Z0-9_\-]+)>.*?</\1>", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WORD_RE = re.compile(r"[a-z][a-z'-]{2,23}")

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
        "let's", "i'm", "i've", "we've", "you've", "didn't", "won't", "isn't",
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


def looks_like_secret(word: str) -> bool:
    """Return True if an isolated token still looks sensitive or opaque."""
    if len(word) >= 24:
        return True
    if _SECRET_PREFIX_RE.search(word):
        return True
    if _JWT_RE.search(word):
        return True
    digits = sum(ch.isdigit() for ch in word)
    if digits >= 4:
        return True
    return False


def strip_sensitive(text: str) -> str:
    """Remove secrets, emails, URLs, paths, UUIDs, hashes, and long numbers."""
    if not text:
        return ""
    out = _JWT_RE.sub(" ", text)
    out = _SECRET_PREFIX_RE.sub(" ", out)
    out = _BEARER_RE.sub(" ", out)
    out = _SECRET_KV_RE.sub(" ", out)
    out = _EMAIL_RE.sub(" ", out)
    out = _URL_RE.sub(" ", out)
    out = _WIN_PATH_RE.sub(" ", out)
    out = _UNIX_PATH_RE.sub(" ", out)
    out = _REL_PATH_RE.sub(" ", out)
    out = _UUID_RE.sub(" ", out)
    out = _LONG_HEX_RE.sub(" ", out)
    out = _LONG_OPAQUE_RE.sub(" ", out)
    out = _LONG_NUM_RE.sub(" ", out)
    return out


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
    counts: collections.Counter[str] = collections.Counter()
    for raw in _WORD_RE.findall(cleaned.lower()):
        word = raw.strip("'-")
        if len(word) < 3 or len(word) > 24:
            continue
        if word in STOPWORDS or looks_like_secret(word):
            continue
        # Reject words with obvious mixed noise after stripping.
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
    """Extract a safe project basename from a working directory path."""
    if not cwd:
        return "unknown"
    norm = str(cwd).replace("\\", "/").rstrip("/")
    if not norm:
        return "unknown"
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return "unknown"
    # If inside a worktree folder like .../repo/.worktrees/branch or .../worktrees/repo-branch,
    # try to keep the parent project name recognizable without exposing full paths.
    low = [p.lower() for p in parts]
    for marker in (".worktrees", "worktrees"):
        if marker in low:
            idx = low.index(marker)
            if idx >= 1:
                return sanitize_label(parts[idx - 1], fallback="unknown", max_len=40)
    return sanitize_label(parts[-1], fallback="unknown", max_len=40)


def project_name_from_encoded_dir(dirname: str) -> str:
    """Best-effort project name from Claude's encoded folder name (e.g. C--Users-x-Repo)."""
    if not dirname:
        return "unknown"
    # Common Claude format replaces ':' and path separators with '-'.
    if "--" in dirname:
        tail = dirname.split("--")[-1]
    else:
        tail = dirname
    parts = [p for p in tail.split("-") if p]
    if not parts:
        return "unknown"
    # Avoid leaking generic home prefix; take the trailing component if short/meaningful.
    return sanitize_label(parts[-1], fallback="unknown", max_len=40)
