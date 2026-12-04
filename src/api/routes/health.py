"""Health check route.

Liveness for the compose healthcheck plus a pipeline-backlog snapshot so a
stalled stage (e.g. NER down, articles piling up in `sentiment_done`) is visible
without opening a DB shell. Returns 503 when the database is unreachable.
"""

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from src.api.deps import get_db
from src.db.models.article import Article
from src.db.models.source import Source

router = APIRouter(tags=["health"])


@router.get("/health")
def health_check(db: Session = Depends(get_db)):
    """System health — DB connectivity, source counts and per-stage backlog."""
    try:
        db.execute(text("SELECT 1"))
        by_status = dict(
            db.execute(select(Article.status, func.count()).group_by(Article.status)).all()
        )
        source_count, sources_enabled = db.execute(
            select(
                func.count(Source.id),
                func.count(Source.id).filter(Source.enabled.is_(True)),
            )
        ).one()
    except Exception:
        db.rollback()
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "database": "disconnected"},
        )

    return {
        "status": "ok",
        "database": "connected",
        "articles": sum(by_status.values()),
        "pipeline": by_status,
        "sources": source_count or 0,
        "sources_enabled": sources_enabled or 0,
    }
