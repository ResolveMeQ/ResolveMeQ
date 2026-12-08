"""Strip quoted replies and common signature blocks from inbound email text."""

from __future__ import annotations

import re

# Common reply / forward separators
_QUOTE_SEPARATORS = [
    re.compile(r"^>+", re.MULTILINE),
    re.compile(
        r"(?m)^On .+ wrote:\s*$",
    ),
    re.compile(
        r"(?m)^-{2,}\s*Original Message\s*-{2,}\s*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?m)^_{2,}\s*$",
    ),
    re.compile(
        r"(?m)^From:\s.+\nSent:\s.+\nTo:\s",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?m)^Le .+ a écrit\s*:\s*$",
        re.IGNORECASE,
    ),
]

_SIGNATURE_MARKERS = [
    re.compile(r"(?m)^--\s*$"),
    re.compile(r"(?m)^_{3,}\s*$"),
    re.compile(r"(?m)^Sent from my (iPhone|iPad|Android|Galaxy)", re.IGNORECASE),
    re.compile(r"(?m)^Get Outlook for ", re.IGNORECASE),
]


def strip_quoted_reply(text: str) -> str:
    """Keep only the new reply content above the first quote/signature marker."""
    body = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not body.strip():
        return ""

    cut = len(body)
    for pattern in _QUOTE_SEPARATORS + _SIGNATURE_MARKERS:
        m = pattern.search(body)
        if m and m.start() > 0:
            cut = min(cut, m.start())

    # Drop lines that are pure quote prefixes if we didn't find a separator
    lines = body[:cut].split("\n")
    cleaned: list[str] = []
    for line in lines:
        if line.startswith(">"):
            break
        cleaned.append(line)

    return "\n".join(cleaned).strip()


def extract_message_text(
    *,
    stripped_text_reply: str = "",
    text_body: str = "",
    html_body: str = "",
) -> str:
    """
    Prefer provider-stripped reply, else strip quotes from text, else crude HTML→text.
    """
    if (stripped_text_reply or "").strip():
        return strip_quoted_reply(stripped_text_reply)

    if (text_body or "").strip():
        return strip_quoted_reply(text_body)

    html = html_body or ""
    if not html.strip():
        return ""
    # Very small HTML→text fallback (no dependency on bleach/html2text)
    plain = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
    plain = re.sub(r"(?i)<br\s*/?>", "\n", plain)
    plain = re.sub(r"(?i)</p>", "\n", plain)
    plain = re.sub(r"(?s)<[^>]+>", " ", plain)
    plain = re.sub(r"[ \t]+\n", "\n", plain)
    plain = re.sub(r"\n{3,}", "\n\n", plain)
    plain = re.sub(r"[ \t]{2,}", " ", plain)
    return strip_quoted_reply(plain)
