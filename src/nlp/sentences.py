"""Shared, model-free sentence segmentation with character offsets.

A boundary is sentence punctuation followed by whitespace, or a newline, so
"6.3" / "skopje.mk" never split. A punctuation boundary is ignored when the
next sentence starts lowercase or the previous one ends in an initialism
("U.S.", "J."), so "The U.S. sent ..." stays one sentence.
"""

import re

_BOUNDARY = re.compile(r"(?<=[.!?…])\s+|\n+")
# Previous text ends in single-letter abbreviations: "U.S.", "J.", "e.g."
_INITIALISM = re.compile(r"(?:^|[\s(])(?:\w\.)+$")


def _is_false_boundary(text: str, start: int, end: int) -> bool:
    if "\n" in text[start:end] or end >= len(text):
        return False
    nxt = text[end]
    return nxt.islower() or bool(_INITIALISM.search(text, max(0, start - 12), start))


def sentence_spans(text: str) -> list[tuple[int, int, str]]:
    """(start, end, sentence) for each non-empty sentence; offsets index `text`."""
    out: list[tuple[int, int, str]] = []
    if not text:
        return out
    pos = 0
    for m in _BOUNDARY.finditer(text):
        if _is_false_boundary(text, m.start(), m.end()):
            continue
        _add(text, pos, m.start(), out)
        pos = m.end()
    _add(text, pos, len(text), out)
    return out


def _add(text: str, start: int, end: int, out: list) -> None:
    seg = text[start:end]
    stripped = seg.strip()
    if stripped:
        s = start + (len(seg) - len(seg.lstrip()))
        out.append((s, s + len(stripped), stripped))


def split_sentences(text: str) -> list[str]:
    return [s for _, _, s in sentence_spans(text)]
