#!/usr/bin/env python
"""Re-key entity nodes after a change to `normalize_entity`.

Canonical keys are derived from surface forms, so the stored key of a node is
recomputed from its aliases (the raw forms seen in articles). A node is re-keyed
only when none of its aliases produces its current key any more, e.g. after
hyphens became word separators:

    "northmacedonia" (aliases: North-Macedonia)  ->  "north macedonia"

If a node with the new (key, label) already exists, the two are merged
losslessly (src.nlp.merge.merge_nodes); otherwise the node is renamed and its
mentions' normalized_text updated. Idempotent: a second run changes nothing.

Usage:
    DRY_RUN=1 docker compose run --rm worker scripts/renormalize_entities.py
    docker compose run --rm worker scripts/renormalize_entities.py
"""

import logging
import os
import sys
from collections import Counter

from sqlalchemy import select, text

from src.db.models.entity_node import EntityNode
from src.db.session import SessionLocal
from src.nlp.merge import merge_nodes
from src.nlp.normalize import normalize_entity

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def plan(nodes) -> dict[int, str]:
    """{node_id: new_key} for nodes whose current key no alias produces any more."""
    out = {}
    for nid, canonical, label, aliases in nodes:
        keys = Counter(k for a in (aliases or []) if (k := normalize_entity(a, label)))
        if not keys or canonical in keys:
            continue
        out[nid] = max(keys.items(), key=lambda kv: (kv[1], kv[0]))[0][:500]
    return out


def renormalize(dry_run: bool = False) -> tuple[int, int]:
    renamed = merged = 0
    with SessionLocal() as session:
        nodes = session.execute(
            select(
                EntityNode.id, EntityNode.canonical_text, EntityNode.label, EntityNode.aliases
            ).order_by(EntityNode.id)
        ).all()
        label_of = {n.id: n.label for n in nodes}
        old_key = {n.id: n.canonical_text for n in nodes}
        changes = plan(nodes)
        logger.info("%d of %d nodes need a new key", len(changes), len(nodes))

        for nid in changes:
            # Re-plan against current state: an earlier merge in this run may
            # have given this node an alias that produces its key again.
            row = session.execute(
                select(
                    EntityNode.id, EntityNode.canonical_text, EntityNode.label, EntityNode.aliases
                ).where(EntityNode.id == nid)
            ).one_or_none()
            key = plan([row]).get(nid) if row else None
            if key is None:
                continue
            label = label_of[nid]
            target = session.execute(
                select(EntityNode.id).where(
                    EntityNode.canonical_text == key, EntityNode.label == label
                )
            ).scalar()
            if target is not None and target != nid:
                logger.info("MERGE %r (id=%d) -> %r (id=%d)", old_key[nid], nid, key, target)
                if not dry_run:
                    merge_nodes(session, target, [nid])
                merged += 1
            else:
                logger.info("RENAME %r -> %r (id=%d)", old_key[nid], key, nid)
                if not dry_run:
                    session.execute(
                        text(
                            "UPDATE entity_nodes SET canonical_text = :k, updated_at = now()"
                            " WHERE id = :id"
                        ),
                        {"k": key, "id": nid},
                    )
                    session.execute(
                        text("UPDATE entities SET normalized_text = :k WHERE node_id = :id"),
                        {"k": key, "id": nid},
                    )
                renamed += 1
        if not dry_run:
            session.commit()
    logger.info("Renamed %d, merged %d (dry_run=%s)", renamed, merged, dry_run)
    return renamed, merged


if __name__ == "__main__":
    renormalize(dry_run=os.environ.get("DRY_RUN") == "1")
    sys.exit(0)
