"""Extractive summarization — lightweight, no model (Phase 7).

Splits an article into sentences and picks the most salient ones by lead
position + length, capping at `max_chars`. Runs in the extract worker (which
already has the article body), so no extra ML stage is needed.
"""

from src.nlp.sentences import split_sentences  # noqa: F401 (re-exported for callers)


def _scores(sentences: list[str]) -> list[tuple[float, int]]:
    n = len(sentences)
    out = []
    for i, s in enumerate(sentences):
        lead = 1.0 - (i / max(1, n))  # earlier sentences score higher
        length_bonus = 0.0 if 40 <= len(s) <= 220 else -0.4
        out.append((lead + length_bonus, i))
    return out


def extractive_summary(text: str, max_chars: int = 220) -> str:
    sentences = split_sentences(text)
    if not sentences:
        return ""
    if sum(len(s) for s in sentences) <= max_chars:
        return " ".join(sentences)

    chosen: list[str] = []
    used = 0
    for _, idx in sorted(_scores(sentences), key=lambda x: (-x[0], x[1])):
        s = sentences[idx]
        if used and used + len(s) + 1 > max_chars:
            break
        chosen.append(s)
        used += len(s) + 1

    # restore original reading order
    order = {id(s): i for i, s in enumerate(sentences)}
    chosen.sort(key=lambda s: order[id(s)])
    return " ".join(chosen)
