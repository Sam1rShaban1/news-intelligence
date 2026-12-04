"""Worker wrapper for periodic Wikidata synonym merging.

After `link_wikidata` resolves entity nodes to Q-ids, nodes that share the same
Q-id (e.g. `shkup` / `skopje`) denote the same real-world entity and should be
collapsed. This runs right after linking in the scheduler so the merge happens
automatically instead of requiring a manual `scripts/merge_by_wikidata.py` run.

Merging is lossless: see `src.nlp.merge.merge_nodes`, the shared implementation
that repoints mentions, edges, relationships, watchlists, alert rules and
stories before deleting the merged-away nodes (every FK to entity_nodes is
CASCADE / SET NULL, so a plain delete would silently destroy data).
"""

import logging

from sqlalchemy import select

from src.db.models.entity_node import EntityNode
from src.db.session import SessionLocal
from src.nlp.merge import merge_nodes

logger = logging.getLogger(__name__)


def run_merge_wikidata(dry_run: bool = False) -> int:
    """Merge canonical nodes that resolve to the same Wikidata Q-id. Returns count.

    Safe to call on a timer: it only touches nodes that already share a Q-id, so once
    the graph is fully merged it becomes a cheap no-op.
    """
    merges = 0
    with SessionLocal() as db:
        rows = db.execute(
            select(EntityNode.id, EntityNode.wikidata_id, EntityNode.mention_count).where(
                EntityNode.wikidata_id.isnot(None)
            )
        ).all()
        groups: dict[str, list[tuple[int, int]]] = {}
        for nid, qid, mc in rows:
            groups.setdefault(qid, []).append((nid, mc or 0))

        for qid, members in sorted(groups.items()):
            if len(members) < 2:
                continue
            members.sort(key=lambda m: (-m[1], m[0]))
            canonical = members[0][0]
            others = [m[0] for m in members[1:]]
            logger.info(
                "merge Wikidata %s -> canonical node %d (%d nodes)", qid, canonical, len(members)
            )
            if not dry_run:
                merge_nodes(db, canonical, others)
            merges += 1

        if not dry_run:
            db.commit()
        logger.info("Wikidata merge: %d groups merged (dry_run=%s)", merges, dry_run)
        return merges
