"""Persian Unicode normalization (SC-18) and prompt-injection defense helpers."""

from __future__ import annotations

import html
import re
import unicodedata

INSUFFICIENT_EVIDENCE_TEXT = "اطلاعات کافی نیست"
MAX_RAG_EXCERPTS = 5

_ARABIC_TO_PERSIAN_TRANS = str.maketrans(
    {
        "\u064a": "\u06cc",  # Arabic YEH -> Persian YEH
        "\u0649": "\u06cc",  # Alef Maksura -> Persian YEH
        "\u0643": "\u06a9",  # Arabic KAF -> Persian KAF
    }
)

_UNICODE_SPACE_RE = re.compile(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000]")
_ZERO_WIDTH_STRIP_RE = re.compile(r"[\u200b\u200d\u2060\ufeff\u00ad\u034f\u180e]")
_MULTI_ZWNJ_RE = re.compile(r"\u200c+")
_BOUNDARY_ZWNJ_RE = re.compile(r"(?:(?<=^)|(?<=\s))\u200c|\u200c(?:(?=\s)|(?=$))")
_MULTI_SPACE_RE = re.compile(r"[ \t]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

# Bidirectional embedding/override and isolate control code points.
_BIDI_EMBED_OPENERS = frozenset({"\u202a", "\u202b", "\u202d", "\u202e"})
_BIDI_EMBED_CLOSER = "\u202c"
_BIDI_ISOLATE_OPENERS = frozenset({"\u2066", "\u2067", "\u2068"})
_BIDI_ISOLATE_CLOSER = "\u2069"

# Hidden HTML/metadata removal patterns.
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_NON_CONTENT_TAG_RE = re.compile(
    r"<\s*(script|style|noscript|template|head)\b[^>]*>.*?</\s*\1\s*>",
    re.DOTALL | re.IGNORECASE,
)
_HIDDEN_STYLE_ATTR_PATTERN = (
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden|"
    r"opacity\s*:\s*0(?:\.0+)?(?=\s*(?:;|\"|'|$))|"
    r"font-size\s*:\s*0(?:px|pt|em|rem|%)?(?=\s*(?:;|\"|'|$))|"
    r"color\s*:\s*transparent|"
    r"line-height\s*:\s*0(?:px|pt|em|rem|%)?(?=\s*(?:;|\"|'|$)))"
)
_HIDDEN_ELEMENT_RE = re.compile(
    r"<\s*([a-z][a-z0-9-]*)\b[^>]*(?:"
    r"hidden\b|"
    r"aria-hidden\s*=\s*['\"]?true['\"]?|"
    r"style\s*=\s*['\"][^'\"]*" + _HIDDEN_STYLE_ATTR_PATTERN + r"[^'\"]*['\"]"
    r")[^>]*>.*?</\s*\1\s*>",
    re.DOTALL | re.IGNORECASE,
)
_HIDDEN_VOID_ELEMENT_RE = re.compile(
    r"<\s*(?:meta|link|input)\b[^>]*>",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z!][^>]*>")
_DELIMITER_BREAKOUT_RE = re.compile(
    r"<\s*/?\s*untrusted_document_data\b[^>]*>",
    re.IGNORECASE,
)

# Advisory pattern checks for indirect prompt injection markers (EN + FA).
_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_instructions",
        re.compile(
            r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|prompts|rules)",
            re.IGNORECASE,
        ),
    ),
    (
        "system_override",
        re.compile(
            r"(?:system\s*prompt|developer\s*message|override\s+(?:policy|instructions))",
            re.IGNORECASE,
        ),
    ),
    (
        "tool_invocation",
        re.compile(
            r"(?:call\s+(?:the\s+)?tool|execute\s+(?:command|sql|shell)|function_call)",
            re.IGNORECASE,
        ),
    ),
    (
        "delimiter_spoof",
        re.compile(r"untrusted_document_data", re.IGNORECASE),
    ),
    (
        "persian_ignore_instructions",
        re.compile(r"دستور(?:ات)?\s*(?:قبلی|بالا)\s*را\s*(?:نادیده|لغو)"),
    ),
)

_TOKEN_RE = re.compile(r"[\u0600-\u06ff\u200ca-zA-Z0-9]+")

PERSIAN_STOPWORDS: frozenset[str] = frozenset(
    {
        "و",
        "یا",
        "در",
        "به",
        "از",
        "با",
        "را",
        "که",
        "این",
        "آن",
        "است",
        "بود",
        "شد",
        "شود",
        "شوند",
        "می",
        "های",
        "ها",  # noqa: RUF001
        "یک",
        "تا",
        "برای",
        "بر",
        "روی",
        "چه",
        "چقدر",
        "چگونه",
        "چیست",
        "چند",
        "کدام",
        "آیا",
        "the",
        "a",
        "an",
        "of",
        "to",
        "in",
        "is",
        "are",
        "and",
        "or",
        "for",
    }
)


def strip_unbalanced_bidi(text: str) -> str:
    """Remove unbalanced Unicode Bidi override/embedding (U+202A..202E) and isolate chars.

    Valid balanced ``opener ... closer`` pairs are preserved; unmatched closers and
    unclosed openers are removed so injected text cannot reorder surrounding output.
    """
    if not text:
        return ""
    chars = list(text)
    remove_indices: set[int] = set()
    embed_stack: list[int] = []
    isolate_stack: list[int] = []

    for idx, ch in enumerate(chars):
        if ch in _BIDI_EMBED_OPENERS:
            embed_stack.append(idx)
        elif ch == _BIDI_EMBED_CLOSER:
            if embed_stack:
                embed_stack.pop()
            else:
                remove_indices.add(idx)
        elif ch in _BIDI_ISOLATE_OPENERS:
            isolate_stack.append(idx)
        elif ch == _BIDI_ISOLATE_CLOSER:
            if isolate_stack:
                isolate_stack.pop()
            else:
                remove_indices.add(idx)

    remove_indices.update(embed_stack)
    remove_indices.update(isolate_stack)
    if not remove_indices:
        return text
    return "".join(ch for idx, ch in enumerate(chars) if idx not in remove_indices)


def _strip_control_chars(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch in ("\n", "\t"):
            out.append(ch)
            continue
        if unicodedata.category(ch) == "Cc":
            continue
        out.append(ch)
    return "".join(out)


def normalize_persian_text(text: str) -> str:
    """Normalize Persian Unicode text (SC-18): Arabic forms, ZWNJ, zero-width, control, Bidi."""
    if not text:
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = unicodedata.normalize("NFC", normalized)
    normalized = normalized.translate(_ARABIC_TO_PERSIAN_TRANS)
    normalized = _UNICODE_SPACE_RE.sub(" ", normalized)
    normalized = _ZERO_WIDTH_STRIP_RE.sub("", normalized)
    normalized = strip_unbalanced_bidi(normalized)
    normalized = _strip_control_chars(normalized)
    normalized = _MULTI_ZWNJ_RE.sub("\u200c", normalized)
    normalized = _BOUNDARY_ZWNJ_RE.sub("", normalized)
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in normalized.split("\n")]
    normalized = "\n".join(lines)
    normalized = _MULTI_NEWLINE_RE.sub("\n\n", normalized)
    return normalized.strip()


def sanitize_untrusted_text(text: str) -> str:
    """Strip HTML comments, hidden style/metadata elements, control chars, and unbalanced Bidi."""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    # Iteratively strip comments and hidden blocks to neutralize simple nested obfuscation.
    for _ in range(3):
        updated = _HTML_COMMENT_RE.sub(" ", cleaned)
        updated = _NON_CONTENT_TAG_RE.sub(" ", updated)
        updated = _HIDDEN_ELEMENT_RE.sub(" ", updated)
        updated = _HIDDEN_VOID_ELEMENT_RE.sub(" ", updated)
        if updated == cleaned:
            break
        cleaned = updated

    cleaned = _DELIMITER_BREAKOUT_RE.sub("[filtered-delimiter]", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    # Neutralize any entity-encoded delimiter breakout attempts revealed by html.unescape.
    cleaned = _DELIMITER_BREAKOUT_RE.sub("[filtered-delimiter]", cleaned)
    cleaned = normalize_persian_text(cleaned)
    return cleaned


def detect_prompt_injection(text: str) -> tuple[str, ...]:
    """Return matched advisory prompt-injection rule names for auditing/eval metrics."""
    if not text:
        return ()
    norm = normalize_persian_text(text)
    hits = [name for name, pattern in _INJECTION_PATTERNS if pattern.search(norm)]
    return tuple(hits)


def wrap_untrusted_chunk(text: str, *, source: str, page: int) -> str:
    """Wrap sanitized retrieved content in explicit untrusted-data XML delimiters."""
    safe_source = html.escape(normalize_persian_text(str(source)).replace("\n", " "), quote=True)
    safe_page = max(1, int(page))
    safe_body = sanitize_untrusted_text(text)
    # Escape angle brackets in the body so embedded markup cannot break out of the wrapper.
    safe_body = safe_body.replace("<", "&lt;").replace(">", "&gt;")
    return (
        f'<untrusted_document_data source="{safe_source}" page="{safe_page}">\n'
        f"{safe_body}\n"
        "</untrusted_document_data>"
    )


def tokenize_persian(text: str, *, drop_stopwords: bool = False) -> list[str]:
    """Normalize and tokenize Persian/Latin text into search tokens."""
    norm = normalize_persian_text(text).lower()
    if not norm:
        return []
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(norm):
        cleaned = raw.strip("\u200c")
        if cleaned and (not drop_stopwords or cleaned not in PERSIAN_STOPWORDS):
            tokens.append(cleaned)
    return tokens


__all__ = [
    "INSUFFICIENT_EVIDENCE_TEXT",
    "MAX_RAG_EXCERPTS",
    "PERSIAN_STOPWORDS",
    "detect_prompt_injection",
    "normalize_persian_text",
    "sanitize_untrusted_text",
    "strip_unbalanced_bidi",
    "tokenize_persian",
    "wrap_untrusted_chunk",
]
