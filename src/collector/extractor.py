"""Article content extractor — trafilatura primary, newspaper4k, then BeautifulSoup.

The page is fetched once (SSRF-guarded) and the HTML handed to each extractor in turn.
"""

import logging
import warnings
from datetime import datetime, timezone
from typing import Any

from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

from config.settings import settings
from src.collector.ssrf import safe_fetch

# The BS4 fallback parses article *HTML*. Some responses (XHTML / Atom-ish bodies)
# make BeautifulSoup emit XMLParsedAsHTMLWarning; we keep the HTML parser (switching
# to the XML parser would break ordinary HTML extraction), so silence just this warning.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

logger = logging.getLogger(__name__)

def _decode(result) -> str:
    """Decode a FetchResult body using the declared charset, falling back to UTF-8."""
    charset = "utf-8"
    for key, value in result.headers:
        if key.lower() == "content-type" and "charset=" in value.lower():
            charset = value.lower().split("charset=")[-1].split(";")[0].strip().strip('"')
    try:
        return result.body.decode(charset, "replace")
    except LookupError:
        return result.body.decode("utf-8", "replace")


def _fetch_html(url: str) -> str:
    """Fetch once through the SSRF guard. Raises on blocked/failed/non-2xx."""
    result = safe_fetch(url, timeout=settings.http_timeout, user_agent=settings.user_agent)
    if result.status >= 400:
        raise RuntimeError(f"HTTP {result.status} for {url}")
    return _decode(result)


def extract_with_trafilatura(url: str, html: str) -> dict[str, Any] | None:
    """trafilatura main-content extraction (strips nav / related links / footers)."""
    try:
        import trafilatura
    except ImportError:
        return None
    try:
        doc = trafilatura.bare_extraction(
            html,
            url=url,
            include_comments=False,
            include_tables=False,
            with_metadata=True,
            as_dict=True,
        )
    except Exception as e:
        logger.debug("trafilatura failed for %s: %s", url, e)
        return None
    if not doc:
        return None
    text = (doc.get("text") or "").strip()
    if len(text) < 200:  # teaser / paywall stub — let the next extractor try
        return None
    published = None
    if doc.get("date"):
        try:
            published = datetime.fromisoformat(doc["date"]).replace(tzinfo=timezone.utc)
        except ValueError:
            published = None
    return {
        "title": doc.get("title") or "",
        "content": text,
        "author": doc.get("author"),
        "published_date": published,
        "summary": doc.get("description") or "",
        "word_count": len(text.split()),
    }


def extract_with_newspaper(url: str, html: str) -> dict[str, Any] | None:
    """newspaper4k extraction from already-fetched HTML. None on failure."""
    try:
        import newspaper

        article = newspaper.Article(url)
        article.download(input_html=html)
        article.parse()

        text = article.text or ""
        if len(text.strip()) < 50:
            return None

        return {
            "title": article.title or "",
            "content": text,
            "author": ", ".join(article.authors) if article.authors else None,
            "published_date": article.publish_date,
            "summary": article.meta_description or "",
            "word_count": len(text.split()),
        }
    except Exception as e:
        logger.debug("newspaper4k failed for %s: %s", url, e)
        return None


def extract_with_bs4(html: str) -> dict[str, Any] | None:
    """BeautifulSoup fallback extraction from already-fetched HTML."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form"]):
        tag.decompose()

    # Title
    title = ""
    if soup.title:
        title = soup.title.get_text(strip=True)

    # Main content: try <article>, then <main>, then largest <div>
    content_el = soup.find("article") or soup.find("main")
    if not content_el:
        paragraphs = soup.find_all("p")
        if not paragraphs:
            return None
        parent_counts: dict[Any, int] = {}
        for p in paragraphs:
            parent = p.parent
            parent_counts[parent] = parent_counts.get(parent, 0) + len(p.get_text())
        content_el = max(parent_counts, key=lambda k: parent_counts[k]) if parent_counts else None
        if content_el is None:
            return None

    paragraphs = content_el.find_all(["p", "h2", "h3", "li"])
    text = "\n\n".join(p.get_text(strip=True) for p in paragraphs if p.get_text(strip=True))

    if len(text.strip()) < 50:
        return None

    author = None
    meta_author = soup.find("meta", attrs={"name": "author"})
    if meta_author:
        author = meta_author.get("content")
    if not author:
        byline = soup.find(class_=lambda c: c and "author" in c.lower() if c else False)
        if byline:
            author = byline.get_text(strip=True)[:200]

    summary = ""
    meta_desc = soup.find("meta", attrs={"name": "description"})
    if meta_desc:
        summary = meta_desc.get("content", "")[:1000]

    return {
        "title": title[:500],
        "content": text,
        "author": author,
        "published_date": None,
        "summary": summary,
        "word_count": len(text.split()),
    }


def extract_article(url: str) -> dict[str, Any]:
    """
    Extract article content: trafilatura, then newspaper4k, then BS4 (one fetch).
    Returns dict with: title, content, author, published_date, summary, word_count.
    Raises RuntimeError if extraction fails.
    """
    html = _fetch_html(url)
    result = (
        extract_with_trafilatura(url, html)
        or extract_with_newspaper(url, html)
        or extract_with_bs4(html)
    )
    if result:
        return result

    raise RuntimeError(f"Extraction failed for {url}")
