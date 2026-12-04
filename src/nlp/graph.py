"""Co-occurrence graph building from extracted entities.

For each analyzed article we:
  1. Resolve each raw mention to a canonical EntityNode (creating/updating as needed).
  2. Record the per-article mention (Entity row with node_id + normalized_text).
  3. For every pair of distinct nodes in the article, increment the undirected
     co-occurrence edge weight by 1.

All three steps are set-based: one upsert for the article's nodes, one bulk
insert for its mentions, and one upsert for its edges, regardless of how many
entities the article has. Counter updates happen inside the database
(`mention_count = mention_count + n`), so concurrent NER replicas never lose
increments, and rows are written in a stable order so replicas touching the
same nodes cannot deadlock.

De-duplication of surface-form variants (shkup / shkupi, transliterated
Cyrillic, digit/diacritic noise) is handled by `normalize_entity`. Further
merging of residual near-duplicates is explicit and reviewable
(scripts/merge_entities.py, Wikidata merge), never implicit during ingestion.
"""

import logging
from collections import defaultdict
from datetime import datetime, timezone
from itertools import combinations

from sqlalchemy import func, literal_column, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.db.models.entity import Entity
from src.db.models.entity_edge import EntityEdge
from src.db.models.entity_node import EntityNode
from src.nlp.normalize import normalize_entity

logger = logging.getLogger(__name__)

NodeKey = tuple[str, str]  # (canonical_text, label)

# Union existing aliases with the incoming ones (JSON column -> set semantics).
_MERGE_ALIASES = literal_column(
    "(SELECT coalesce(json_agg(DISTINCT a), '[]'::json) FROM ("
    "  SELECT json_array_elements_text(coalesce(entity_nodes.aliases, '[]'::json)) AS a"
    "  UNION"
    "  SELECT json_array_elements_text(excluded.aliases)"
    ") s)"
)


def upsert_nodes(
    session, aliases_by_key: dict[NodeKey, list[str]], now: datetime
) -> dict[NodeKey, int]:
    """Create-or-update canonical nodes in one statement. Returns key -> node id.

    `mention_count` grows by the number of distinct raw surface forms per node,
    matching the previous per-mention semantics.
    """
    if not aliases_by_key:
        return {}
    rows = [
        {
            "canonical_text": canonical,
            "label": label,
            "aliases": sorted(set(aliases)),
            "mention_count": len(set(aliases)),
            "first_seen": now,
            "last_seen": now,
        }
        for (canonical, label), aliases in sorted(aliases_by_key.items())
    ]
    stmt = pg_insert(EntityNode).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["canonical_text", "label"],
        set_={
            "mention_count": EntityNode.mention_count + stmt.excluded.mention_count,
            "last_seen": stmt.excluded.last_seen,
            "aliases": _MERGE_ALIASES,
            "updated_at": func.now(),
        },
    ).returning(EntityNode.id, EntityNode.canonical_text, EntityNode.label)
    return {(r.canonical_text, r.label): r.id for r in session.execute(stmt)}


def increment_cooccurrence(session, node_ids: list[int]) -> None:
    """Increment undirected co-occurrence edges for all pairs in `node_ids`."""
    pairs = list(combinations(sorted(set(node_ids)), 2))
    if not pairs:
        return
    stmt = pg_insert(EntityEdge).values(
        [{"node_a_id": a, "node_b_id": b, "weight": 1} for a, b in pairs]
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["node_a_id", "node_b_id"],
        set_={"weight": EntityEdge.weight + 1},
    )
    session.execute(stmt)


_RETRACT_NODES = text(
    "UPDATE entity_nodes n SET mention_count = greatest(n.mention_count - v.c, 0)"
    " FROM unnest(CAST(:ids AS int[]), CAST(:counts AS int[])) AS v(id, c)"
    " WHERE n.id = v.id"
)
_RETRACT_EDGES = text(
    "UPDATE entity_edges SET weight = weight - 1"
    " WHERE node_a_id = ANY(:ids) AND node_b_id = ANY(:ids)"
)
_DROP_EMPTY_EDGES = text(
    "DELETE FROM entity_edges"
    " WHERE weight <= 0 AND node_a_id = ANY(:ids) AND node_b_id = ANY(:ids)"
)


def retract_article_graph(session, article_id: int) -> None:
    """Undo an article's previous contribution to node counts and edge weights.

    Makes `build_article_graph` idempotent: re-running NER on an article (manual
    re-run, or a zombie reclaim that raced the original worker) replaces its
    contribution instead of adding to it. Mentions are the source of truth for
    what the article contributed: each mention row added 1 to its node's
    `mention_count`, and the article's distinct node set added 1 to each edge.
    """
    per_node: dict[int, int] = defaultdict(int)
    for (node_id,) in session.execute(
        select(Entity.node_id).where(Entity.article_id == article_id, Entity.node_id.isnot(None))
    ):
        per_node[node_id] += 1
    if not per_node:
        return
    ids = sorted(per_node)
    session.execute(_RETRACT_NODES, {"ids": ids, "counts": [per_node[i] for i in ids]})
    if len(ids) > 1:
        session.execute(_RETRACT_EDGES, {"ids": ids})
        session.execute(_DROP_EMPTY_EDGES, {"ids": ids})


def build_article_graph(
    session, article_id: int, raw_entities: list[dict]
) -> dict[NodeKey, int]:
    """
    Resolve `raw_entities` (list of {text, label, start, end, confidence})
    into canonical nodes + mentions, then build co-occurrence edges.

    Re-runs are idempotent: the article's previous contribution (mention rows,
    node counts, edge weights) is retracted before the new one is written.

    Returns {(canonical_text, label): node_id} for the article's nodes, which
    `build_relationships` reuses instead of looking each node up again.
    """
    now = datetime.now(timezone.utc)

    retract_article_graph(session, article_id)
    session.execute(Entity.__table__.delete().where(Entity.article_id == article_id))

    # One mention row per (raw text, label) — the table's unique key. Keep the
    # highest-confidence occurrence's span.
    best: dict[tuple[str, str], dict] = {}
    for ent in raw_entities:
        raw = (ent.get("text") or "").strip()[:500]
        label = (ent.get("label") or "MISC").upper()
        if not raw:
            continue
        key = (raw, label)
        if key not in best or (ent.get("confidence") or 0) > (best[key].get("confidence") or 0):
            best[key] = ent

    aliases_by_key: dict[NodeKey, list[str]] = defaultdict(list)
    canon_of: dict[tuple[str, str], str] = {}
    for raw, label in best:
        canonical = normalize_entity(raw, label)[:500]
        if canonical:
            canon_of[(raw, label)] = canonical
            aliases_by_key[(canonical, label)].append(raw)

    node_map = upsert_nodes(session, aliases_by_key, now)

    mentions = [
        {
            "article_id": article_id,
            "text": raw,
            "label": label,
            "start_pos": ent.get("start"),
            "end_pos": ent.get("end"),
            "confidence": ent.get("confidence"),
            "normalized_text": canon_of[(raw, label)],
            "node_id": node_map[(canon_of[(raw, label)], label)],
        }
        for (raw, label), ent in best.items()
        if (raw, label) in canon_of
    ]
    if mentions:
        session.execute(pg_insert(Entity).values(mentions))

    increment_cooccurrence(session, list(node_map.values()))
    return node_map

