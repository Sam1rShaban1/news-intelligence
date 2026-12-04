"""Search route — PostgreSQL full-text search across articles with filters."""

import heapq
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import Float, String, bindparam, cast, desc, func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.types import UserDefinedType

from config.settings import settings
from src.api.deps import get_db
from src.api.search_query import apply_filters
from src.db.models.article import Article
from src.db.models.entity import Entity
from src.db.models.entity_node import EntityNode
from src.db.models.source import Source
from src.nlp.embeddings import EMBED_DIM, cosine, get_embedder
from src.nlp.normalize import normalize_text


class _Vector(UserDefinedType):
    """pgvector `vector(N)` for casts only (the column itself stays float[])."""

    cache_ok = True

    def get_col_spec(self, **kw) -> str:
        return f"vector({EMBED_DIM})"


router = APIRouter(tags=["search"])


class SemanticQuery(BaseModel):
    text: str
    limit: int = 20
    language: str | None = None


@router.get("/search")
def search_articles(
    q: str | None = Query(default=None, min_length=2, description="Full-text query"),
    language: str | None = Query(
        default=None, description="Comma-separated languages (mk,sq,en,tr)",
    ),
    sentiment: str | None = Query(default=None, description="Comma-separated pos/neg/neutral"),
    source_id: int | None = Query(default=None, description="Filter by source id"),
    entity: str | None = Query(
        default=None, description="Only articles mentioning this entity (canonical text)",
    ),
    predicate: str | None = Query(
        default=None, description="Only articles with a relationship of this predicate",
    ),
    date_from: date | None = Query(
        default=None, description="Articles discovered on/after this date",
    ),
    date_to: date | None = Query(
        default=None, description="Articles discovered on/before this date",
    ),
    sort: str = Query(default="auto", description="rank | recent | auto"),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    """
    Full-text search + filtered browse across articles.
    If `q` is omitted the endpoint acts as a filtered browser. Results include
    sentiment, language, source and the article's top entities.
    """
    sort_mode = sort
    if sort_mode == "auto":
        sort_mode = "rank" if q else "recent"

    # Total count (same filters, no columns/order/limit)
    count_stmt = apply_filters(
        select(func.count(Article.id)),
        q, language, sentiment, source_id, entity, predicate, date_from, date_to,
    )
    total = db.scalar(count_stmt) or 0

    # Result columns
    sel = select(
        Article.id,
        Article.title,
        Article.url,
        Article.source_id,
        Article.published_date,
        Article.summary,
        Article.sentiment_label,
        Article.language,
        Source.name.label("source_name"),
    ).join(Source, Source.id == Article.source_id)

    if q:
        norm_q = normalize_text(q)
        if norm_q:
            rank_expr = func.ts_rank(
                Article.search_vector, func.websearch_to_tsquery("simple", norm_q)
            )
        else:
            rank_expr = func.literal(0.0)
        sel = sel.add_columns(rank_expr.label("rank"))

    sel = apply_filters(
        sel, q, language, sentiment, source_id, entity, predicate, date_from, date_to
    )

    if q and sort_mode == "rank":
        sel = sel.order_by(desc("rank"))
    else:
        sel = sel.order_by(desc(Article.discovered_at))

    sel = sel.limit(limit).offset(offset)
    rows = db.execute(sel).all()

    # Top entities per result article (single query, grouped in Python)
    article_ids = [r.id for r in rows]
    ent_map: dict[int, list[dict]] = {}
    if article_ids:
        ent_rows = db.execute(
            select(
                Entity.article_id,
                EntityNode.canonical_text,
                EntityNode.label,
            )
            .join(EntityNode, Entity.node_id == EntityNode.id)
            .where(Entity.article_id.in_(article_ids))
        ).all()
        for er in ent_rows:
            ent_map.setdefault(er.article_id, []).append(
                {"text": er.canonical_text, "label": er.label}
            )

    return {
        "total": total,
        "query": q,
        "limit": limit,
        "offset": offset,
        "results": [
            {
                "id": r.id,
                "title": r.title,
                "url": r.url,
                "source_id": r.source_id,
                "source_name": r.source_name,
                "published_date": r.published_date.isoformat() if r.published_date else None,
                "summary": r.summary,
                "sentiment_label": r.sentiment_label,
                "language": r.language,
                "rank": (
                    round(float(r.rank), 4)
                    if q and getattr(r, "rank", None) is not None
                    else None
                ),
                "entities": ent_map.get(r.id, [])[:5],
            }
            for r in rows
        ],
    }


_PGVECTOR: bool | None = None


def _has_pgvector(db: Session) -> bool:
    """True if the pgvector extension is installed (checked once per process)."""
    global _PGVECTOR
    if _PGVECTOR is None:
        _PGVECTOR = bool(
            db.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")).scalar()
        )
    return _PGVECTOR


@router.post("/search/semantic", response_model=None)
def semantic_search(body: SemanticQuery, db: Session = Depends(get_db)) -> dict:
    """Nearest-neighbour search over precomputed article embeddings (VPS tier).

    Returns analyzed articles most similar to `text` by cosine similarity. Requires
    embeddings to have been computed by the embeddings worker (FEATURE_EMBEDDINGS).
    """
    if not settings.feature_embeddings:
        raise HTTPException(
            status_code=503, detail="Semantic search is disabled (FEATURE_EMBEDDINGS=false)"
        )
    q = (body.text or "").strip()
    if len(q) < 2:
        raise HTTPException(status_code=400, detail="Query too short")

    qvec = get_embedder().embed([q])[0]
    limit = max(1, min(body.limit, 100))

    if _has_pgvector(db):
        # Index-backed ANN (HNSW expression index from migration 015).
        # Must match the index expression exactly for the planner to use HNSW.
        # CAST(articles.embedding AS vector(384)) is the same expression tree as
        # the index's (embedding::vector(384)).
        qparam = bindparam("qvec", str(list(qvec)), type_=String)
        dist = (
            cast(Article.embedding, _Vector())
            .op("<=>", return_type=Float)(cast(qparam, _Vector()))
            .self_group()
        )
        stmt = (
            select(Article.id, (1 - dist).label("sim"))
            .where(Article.status == "analyzed", Article.embedding.isnot(None))
            .order_by(dist)
            .limit(limit)
        )
        if body.language:
            stmt = stmt.where(Article.language == body.language)
        ranked = [(r.sim, r.id) for r in db.execute(stmt)]
    else:
        # Plain Postgres (Pi): brute force, but only load id + vector.
        stmt = select(Article.id, Article.embedding).where(
            Article.status == "analyzed", Article.embedding.isnot(None)
        )
        if body.language:
            stmt = stmt.where(Article.language == body.language)
        ranked = heapq.nlargest(
            limit, ((cosine(qvec, emb), aid) for aid, emb in db.execute(stmt))
        )

    ranked = [(sim, aid) for sim, aid in ranked if sim > 0]
    by_id = {
        a.id: (a, name)
        for a, name in db.execute(
            select(Article, Source.name)
            .join(Source, Source.id == Article.source_id)
            .where(Article.id.in_([aid for _, aid in ranked]))
        )
    }
    top = [(sim, *by_id[aid]) for sim, aid in ranked if aid in by_id]

    return {
        "query": q,
        "count": len(top),
        "results": [
            {
                "id": a.id,
                "title": a.title,
                "url": a.url,
                "source_id": a.source_id,
                "source_name": source_name,
                "language": a.language,
                "sentiment_label": a.sentiment_label,
                "published_date": a.published_date.isoformat() if a.published_date else None,
                "summary": a.summary,
                "score": round(sim, 4),
            }
            for sim, a, source_name in top
        ],
    }
