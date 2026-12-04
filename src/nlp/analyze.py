"""Analysis orchestrator — sentiment stage (runs in the main worker).

NER + knowledge-graph building runs in the separate `ner` service. This module
computes language + sentiment for a batch of extracted articles; the worker
persists the results and marks them `sentiment_done` for the ner service.
"""

import logging

from src.db.models.article import Article
from src.nlp.language import detect_language
from src.nlp.sentiment import analyze_sentiment_batch

logger = logging.getLogger(__name__)


def _sentiment_text(article: Article) -> str:
    """Title + body. The title carries most of a news item's polarity, and the
    transformer only sees the first 512 tokens anyway, so lead with it."""
    body = article.content or article.summary or ""
    title = article.title or ""
    return f"{title}. {body}" if title and body else (title or body)


def _language(article: Article) -> str:
    # Title alone is too short for reliable classification; add the lead.
    sample = f"{article.title or ''} {(article.content or '')[:1000]}"
    return detect_language(sample) or "en"


def analyze_batch(articles: list[Article]) -> list[dict]:
    """Return [{language, sentiment}] aligned with `articles`."""
    langs = [_language(a) for a in articles]
    sentiments = analyze_sentiment_batch([_sentiment_text(a) for a in articles], langs)
    return [{"language": lg, "sentiment": s} for lg, s in zip(langs, sentiments)]

