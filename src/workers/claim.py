"""Atomic work claiming shared by the extract / sentiment / NER stages.

A claim is a single `UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP LOCKED)
RETURNING` statement committed immediately. Every claimed row is flipped to the
stage's in-progress status with `started_at = now()` in the same statement, so a
concurrent worker (e.g. `--scale ner=N`) can never claim the same article: the
row is either still locked or already marked in progress. Rows stuck in progress
longer than `zombie_timeout_minutes` (worker killed mid-batch) are reclaimed.
"""

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.db.models.article import Article

_CLAIM_SQL = """
UPDATE articles
   SET status = :in_progress, started_at = now()
 WHERE id IN (
        SELECT id FROM articles
         WHERE (status = ANY(:ready)
                OR (status = :in_progress
                    AND started_at < now() - make_interval(mins => :zombie)))
           AND retry_count < :max_retries
         ORDER BY {order_col} NULLS FIRST
         LIMIT :batch
         FOR UPDATE SKIP LOCKED)
RETURNING id
"""


def claim_batch(
    session: Session,
    *,
    ready: list[str],
    in_progress: str,
    order_col: str,
    batch_size: int,
    zombie_timeout_minutes: int,
    max_retries: int,
) -> list[Article]:
    """Claim up to `batch_size` articles and return them (already committed as claimed)."""
    ids = session.execute(
        text(_CLAIM_SQL.format(order_col=order_col)),
        {
            "ready": ready,
            "in_progress": in_progress,
            "zombie": zombie_timeout_minutes,
            "max_retries": max_retries,
            "batch": batch_size,
        },
    ).scalars().all()
    session.commit()
    if not ids:
        return []
    rows = session.query(Article).filter(Article.id.in_(ids)).all()
    order = {i: n for n, i in enumerate(ids)}
    return sorted(rows, key=lambda a: order.get(a.id, 0))
