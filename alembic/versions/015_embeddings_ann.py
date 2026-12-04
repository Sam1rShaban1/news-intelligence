"""Real embeddings + pgvector ANN index (when available).

* Clears existing embeddings: until now every deployment silently used the
  MD5 hashing fallback (the fastembed import referenced a non-existent class),
  and those vectors are not comparable with real model vectors. The embeddings
  worker recomputes them.
* If the `vector` extension is installable (pgvector image, i.e. the VPS
  compose), creates it plus an HNSW expression index on the existing float[]
  column, so the schema stays portable to plain Postgres (the Pi) while the
  VPS gets index-backed nearest-neighbour search.

Revision ID: 015
Revises: 014
Create Date: 2026-12-04
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "015"
down_revision: Union[str, None] = "014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

EMBED_DIM = 384


def _pgvector_available(bind) -> bool:
    return bool(
        bind.execute(
            sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
        ).scalar()
    )


def upgrade() -> None:
    op.execute("UPDATE articles SET embedding = NULL, embedded_at = NULL")
    bind = op.get_bind()
    if _pgvector_available(bind):
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
        op.execute(
            "CREATE INDEX IF NOT EXISTS idx_articles_embedding_hnsw ON articles "
            f"USING hnsw ((embedding::vector({EMBED_DIM})) vector_cosine_ops) "
            "WHERE embedding IS NOT NULL"
        )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_articles_embedding_hnsw")
