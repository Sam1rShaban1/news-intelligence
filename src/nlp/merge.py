"""Lossless merging of canonical entity nodes.

The single implementation behind every node merge (similarity merge, Wikidata
merge, re-normalization). Every table that references `entity_nodes` uses
`ON DELETE CASCADE` / `SET NULL`, so deleting a merged-away node without first
repointing its references silently destroys data. `merge_nodes` repoints all
of them:

  * entities (mentions)      -> node_id + normalized_text
  * entity_edges             -> repointed; pairs that collide are summed;
                                edges between merged nodes are dropped
  * relationships            -> repointed; duplicate triples collapsed;
                                self-relations dropped
  * watchlist_items          -> moved if the canonical node is not watched
  * alert_rules              -> entity filter repointed
  * stories.entity_node_ids  -> ids replaced and de-duplicated
  * entity_nodes             -> mention counts summed, aliases unioned,
                                first/last seen widened, Wikidata id kept

Existing row ids are preserved where a row survives (edges/relationships are
updated in place, not re-inserted).
"""

from collections import defaultdict

from sqlalchemy import text

_NODE_FOLD = text(
    """
UPDATE entity_nodes c SET
    mention_count = c.mention_count + v.mc,
    aliases = (
        SELECT coalesce(json_agg(DISTINCT a ORDER BY a), '[]'::json) FROM (
            SELECT json_array_elements_text(coalesce(aliases, '[]'::json)) AS a
              FROM entity_nodes WHERE id = :c OR id = ANY(:v)
        ) s
    ),
    first_seen = least(c.first_seen, v.first_seen),
    last_seen = greatest(c.last_seen, v.last_seen),
    wikidata_id = coalesce(c.wikidata_id, v.wikidata_id),
    updated_at = now()
FROM (
    SELECT coalesce(sum(mention_count), 0) AS mc, min(first_seen) AS first_seen,
           max(last_seen) AS last_seen, min(wikidata_id) AS wikidata_id
      FROM entity_nodes WHERE id = ANY(:v)
) v
WHERE c.id = :c
"""
)

_STORIES = text(
    """
UPDATE stories SET entity_node_ids = (
    SELECT coalesce(array_agg(DISTINCT y ORDER BY y), ARRAY[]::integer[]) FROM (
        SELECT CASE WHEN x = ANY(:v) THEN :c ELSE x END AS y
          FROM unnest(entity_node_ids) AS t(x)
    ) s
)
WHERE entity_node_ids && CAST(:v AS integer[])
"""
)


def merge_nodes(session, canonical_id: int, variant_ids) -> int:
    """Fold `variant_ids` into `canonical_id` and delete them. Returns # merged.

    Runs inside the caller's transaction; the caller commits.
    """
    variants = sorted({int(v) for v in variant_ids} - {int(canonical_id)})
    if not variants:
        return 0
    c = int(canonical_id)
    vset = set(variants)
    p = {"c": c, "v": variants, "all": [c, *variants]}

    def m(node_id: int) -> int:
        return c if node_id in vset else node_id

    # Node aggregates first (reads the variants before they are deleted).
    session.execute(_NODE_FOLD, p)

    # Mentions.
    session.execute(
        text(
            "UPDATE entities SET node_id = :c,"
            " normalized_text = (SELECT canonical_text FROM entity_nodes WHERE id = :c)"
            " WHERE node_id = ANY(:v)"
        ),
        p,
    )

    # Co-occurrence edges: group by the post-merge pair, keep one row, sum weights.
    groups: dict[tuple[int, int], list] = defaultdict(list)
    for eid, a, b, w in session.execute(
        text(
            "SELECT id, node_a_id, node_b_id, weight FROM entity_edges"
            " WHERE node_a_id = ANY(:all) OR node_b_id = ANY(:all)"
        ),
        p,
    ):
        ma, mb = sorted((m(a), m(b)))
        groups[(ma, mb)].append((a in vset or b in vset, eid, w or 0))
    drop, updates = [], []
    for (a, b), rows in groups.items():
        if a == b:
            drop += [r[1] for r in rows]
            continue
        if not any(r[0] for r in rows):
            continue  # untouched pair
        rows.sort()
        drop += [r[1] for r in rows[1:]]
        updates.append({"id": rows[0][1], "a": a, "b": b, "w": sum(r[2] for r in rows)})
    if drop:
        session.execute(text("DELETE FROM entity_edges WHERE id = ANY(:ids)"), {"ids": drop})
    if updates:
        session.execute(
            text(
                "UPDATE entity_edges SET node_a_id = :a, node_b_id = :b, weight = :w"
                " WHERE id = :id"
            ),
            updates,
        )

    # Typed relationships: same idea, keyed by the unique triple.
    rgroups: dict[tuple, list] = defaultdict(list)
    for rid, s, o, pred, art, conf in session.execute(
        text(
            "SELECT id, subject_node_id, object_node_id, predicate, article_id, confidence"
            " FROM relationships WHERE subject_node_id = ANY(:all) OR object_node_id = ANY(:all)"
        ),
        p,
    ):
        rgroups[(m(s), m(o), pred, art)].append((s in vset or o in vset, rid, conf))
    rdrop, rupdates = [], []
    for (s, o, _pred, _art), rows in rgroups.items():
        if s == o:
            rdrop += [r[1] for r in rows]
            continue
        if not any(r[0] for r in rows):
            continue
        rows.sort(key=lambda r: (r[0], r[1]))
        rdrop += [r[1] for r in rows[1:]]
        confs = [r[2] for r in rows if r[2] is not None]
        rupdates.append({"id": rows[0][1], "s": s, "o": o, "conf": max(confs) if confs else None})
    if rdrop:
        session.execute(text("DELETE FROM relationships WHERE id = ANY(:ids)"), {"ids": rdrop})
    if rupdates:
        session.execute(
            text(
                "UPDATE relationships SET subject_node_id = :s, object_node_id = :o,"
                " confidence = :conf WHERE id = :id"
            ),
            rupdates,
        )

    # Watchlist (node_id is the PK): carry one watch over if canonical isn't watched.
    session.execute(
        text(
            "UPDATE watchlist_items SET node_id = :c"
            " WHERE node_id = (SELECT min(node_id) FROM watchlist_items WHERE node_id = ANY(:v))"
            " AND NOT EXISTS (SELECT 1 FROM watchlist_items WHERE node_id = :c)"
        ),
        p,
    )
    session.execute(
        text("UPDATE alert_rules SET entity_node_id = :c WHERE entity_node_id = ANY(:v)"), p
    )
    session.execute(_STORIES, p)

    session.execute(text("DELETE FROM entity_nodes WHERE id = ANY(:v)"), p)
    return len(variants)
