"""Deterministic Indirect Prompt-Injection Sanitizer & Secret Redactor.

Strips hidden DOM elements, HTML comments, scripts/styles, and invisible/bidi
Unicode characters before external text enters LLM context.
"""
from __future__ import annotations

import re
from typing import Iterable

from bs4 import BeautifulSoup, Comment, Tag

INVISIBLE_UNICODE_RE = re.compile(
    "["
    "\u200b"        # zero-width space (ZWNJ/ZWJ U+200C/D are handled by JOINER_RE)
    "\u200e\u200f"  # LRM / RLM
    "\u202a-\u202e"  # bidi embedding/override
    "\u2060-\u2069"  # word joiner & bidi isolates
    "\ufeff"         # BOM / ZWNBSP
    "\u00ad"         # soft hyphen
    "\u034f"         # combining grapheme joiner
    "\u180e"         # mongolian vowel separator
    "\U000e0000-\U000e007f"  # Unicode TAG block ("ASCII smuggling")
    "\U000e0100-\U000e01ef"  # variation selectors supplement
    "]"
)

# ZWNJ/ZWJ are required orthography inside Persian/Urdu/Indic words: keep them only
# between two word characters, strip every other occurrence.
JOINER_RE = re.compile(r"(?<!\w)[\u200c\u200d]|[\u200c\u200d](?!\w)")

CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

HIDDEN_STYLE_PATTERNS = (
    re.compile(r"display\s*:\s*none", re.I),
    re.compile(r"visibility\s*:\s*hidden", re.I),
    re.compile(r"opacity\s*:\s*0(?:\.0+)?(?:\s*;|$)", re.I),
    re.compile(r"font-size\s*:\s*0(?:px|em|rem|pt|%)?(?:\s*;|$)", re.I),
    re.compile(r"clip-path\s*:\s*inset\(\s*100%", re.I),
    re.compile(r"text-indent\s*:\s*-\d{4,}px", re.I),
)

ZERO_W_RE = re.compile(r"\bwidth\s*:\s*0(?:px|em|rem|%)?(?:\s*;|$)", re.I)
ZERO_H_RE = re.compile(r"\bheight\s*:\s*0(?:px|em|rem|%)?(?:\s*;|$)", re.I)

DROP_TAGS = {"script", "style", "noscript", "template", "iframe", "object", "embed", "svg"}

SECRET_PATTERNS = (
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{16,})"),
    re.compile(r"\b(aag_(?:live|agent)_[A-Za-z0-9_\-]{12,})"),
    re.compile(r"\b(fc-[A-Za-z0-9_\-]{16,})"),
    re.compile(r"\b(gh[opsu]_[A-Za-z0-9]{20,})"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{16,}", re.I),
    re.compile(r"((?:x-api-key|api[_-]?key|token|secret)\s*[:=]\s*)[A-Za-z0-9._\-]{12,}", re.I),
)


def strip_invisible_unicode(text: str) -> tuple[str, int]:
    if not text:
        return "", 0
    cleaned, n1 = INVISIBLE_UNICODE_RE.subn("", text)
    cleaned, n2 = CONTROL_CHARS_RE.subn("", cleaned)
    cleaned, n3 = JOINER_RE.subn("", cleaned)
    return cleaned, n1 + n2 + n3


def _is_hidden_tag(tag: Tag) -> bool:
    if not isinstance(tag, Tag) or tag.attrs is None:
        return False
    if tag.name in DROP_TAGS:
        return True
    if tag.has_attr("hidden"):
        return True
    if str(tag.get("aria-hidden", "")).strip().lower() == "true":
        return True
    if tag.name == "input" and str(tag.get("type", "")).strip().lower() == "hidden":
        return True
    style = str(tag.get("style", ""))
    if style:
        for pat in HIDDEN_STYLE_PATTERNS:
            if pat.search(style):
                return True
        if ZERO_W_RE.search(style) and ZERO_H_RE.search(style):
            return True
    return False


def sanitize_html(html: str) -> tuple[str, dict[str, int]]:
    """Remove hidden DOM nodes, comments, and invisible Unicode before extraction."""
    if not html:
        return "", {"comments_removed": 0, "hidden_nodes_removed": 0, "invisible_chars_removed": 0}

    soup = BeautifulSoup(html, "html.parser")
    comments_removed = 0
    hidden_nodes_removed = 0

    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
        comments_removed += 1

    # Collect first to avoid mutating while traversing
    to_remove = [tag for tag in soup.find_all(True) if _is_hidden_tag(tag)]
    for tag in to_remove:
        if tag.parent is not None:
            tag.decompose()
            hidden_nodes_removed += 1

    cleaned_html, inv_count = strip_invisible_unicode(str(soup))
    return cleaned_html, {
        "comments_removed": comments_removed,
        "hidden_nodes_removed": hidden_nodes_removed,
        "invisible_chars_removed": inv_count,
    }


HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)


def sanitize_text(text: str) -> tuple[str, int]:
    if not text:
        return "", 0
    no_comments = HTML_COMMENT_RE.sub("", text)
    return strip_invisible_unicode(no_comments)


def sanitize_markdown(text: str) -> tuple[str, dict[str, int]]:
    """Strip HTML comments and invisible/bidi Unicode from Markdown payloads."""
    if not text:
        return "", {"comments_removed": 0, "invisible_chars_removed": 0}
    no_comments, comments_removed = HTML_COMMENT_RE.subn("", text)
    cleaned, inv_count = strip_invisible_unicode(no_comments)
    return cleaned, {
        "comments_removed": comments_removed,
        "invisible_chars_removed": inv_count,
    }


def redact_secrets(text: str, extra_secrets: Iterable[str] | None = None) -> str:
    if not text:
        return text
    out = text
    if extra_secrets:
        for sec in extra_secrets:
            if sec and len(sec) >= 8:
                out = out.replace(sec, "[REDACTED]")
    for pat in SECRET_PATTERNS:
        if pat.groups >= 1 and pat.pattern.startswith("("):
            out = pat.sub(lambda m: m.group(1) + "[REDACTED]" if m.lastindex and not m.group(0).startswith(m.group(1) + "[REDACTED]") and m.group(1) != m.group(0) else "[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out
