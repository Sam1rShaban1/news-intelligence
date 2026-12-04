"""Regression tests for the review fixes: graph idempotency, claim ownership,
negated relations, lossless node merging, re-normalization."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from src.db.models.alert import AlertRule
from src.db.models.article import Article
from src.db.models.entity import Entity
from src.db.models.entity_edge import EntityEdge
from src.db.models.entity_node import EntityNode
from src.db.models.relationship import Relationship
from src.db.models.source import Source
from src.db.models.story import Story
from src.db.models.watchlist import WatchlistItem
from src.db.session import SessionLocal
from src.nlp.graph import build_article_graph
from src.nlp.merge import merge_nodes
from src.nlp.relations import build_relationships, detect_predicate
from src.workers.ner_service import still_owns_claim

RAW = [
    {"text": "Jane Doe", "label": "PER", "start": 0, "end": 8, "confidence": 0.9},
    {"text": "Skopje", "label": "LOC", "start": 20, "end": 26, "confidence": 0.9},
    {"text": "Ohrid", "label": "LOC", "start": 30, "end": 35, "confidence": 0.9},
]


def _article(db, n: int, status: str = "ner_running") -> Article:
    src = db.execute(select(Source).where(Source.name == "RF")).scalar()
    if src is None:
        src = Source(name="RF", url="https://example.com/rf")
        db.add(src)
        db.flush()
    a = Article(
        source_id=src.id,
        url=f"https://example.com/rf/{n}",
        url_hash=f"rf{n}",
        title=f"t{n}",
        status=status,
    )
    db.add(a)
    db.flush()
    return a


def _counts(db):
    nodes = {n.canonical_text: n.mention_count for n in db.execute(select(EntityNode)).scalars()}
    edges = sorted(e.weight for e in db.execute(select(EntityEdge)).scalars())
    return nodes, edges


# ---- graph idempotency -------------------------------------------------------


def test_rebuilding_an_article_graph_does_not_inflate_counts():
    with SessionLocal() as db:
        a1, a2 = _article(db, 1), _article(db, 2)
        build_article_graph(db, a1.id, RAW)
        build_article_graph(db, a2.id, RAW)
        db.commit()
        once = _counts(db)

        # Re-run article 1 (manual re-run / zombie reclaim race).
        build_article_graph(db, a1.id, RAW)
        build_article_graph(db, a1.id, RAW)
        db.commit()
        assert _counts(db) == once
        assert once == ({"jane doe": 2, "skopje": 2, "ohrid": 2}, [2, 2, 2])

        # Re-run with fewer entities: the dropped pairs lose this article's weight.
        build_article_graph(db, a1.id, RAW[:2])
        db.commit()
        nodes, edges = _counts(db)
        assert nodes == {"jane doe": 2, "skopje": 2, "ohrid": 1}
        assert edges == [1, 1, 2]


def test_rebuilding_relationships_replaces_old_triples():
    text_ = "Jane Doe met with officials in Skopje today."
    ents = [
        {"text": "Jane Doe", "label": "PER", "start": 0, "end": 8, "confidence": 0.9},
        {"text": "Skopje", "label": "LOC", "start": 31, "end": 37, "confidence": 0.9},
    ]
    with SessionLocal() as db:
        a = _article(db, 3)
        m = build_article_graph(db, a.id, ents)
        assert build_relationships(db, a.id, ents, text_, node_map=m) == 1
        assert build_relationships(db, a.id, ents, "Jane Doe and Skopje.", node_map=m) == 0
        db.commit()
        assert db.query(Relationship).filter(Relationship.article_id == a.id).count() == 0


# ---- claim ownership ---------------------------------------------------------


def test_still_owns_claim_detects_takeover():
    with SessionLocal() as db:
        a = _article(db, 4)
        claimed = datetime.now(timezone.utc) - timedelta(minutes=10)
        a.started_at = claimed
        db.commit()
        aid = a.id

    with SessionLocal() as db:
        assert still_owns_claim(db, aid, claimed)
        db.rollback()
        db.execute(text("UPDATE articles SET started_at = now() WHERE id = :i"), {"i": aid})
        db.commit()
        assert not still_owns_claim(db, aid, claimed)


# ---- relation cues -----------------------------------------------------------


def test_negated_or_denied_relations_are_dropped():
    assert detect_predicate(" denied that it acquired ") is None
    assert detect_predicate(" was not elected by ") is None
    assert detect_predicate(" didn't sign with ") is None
    assert detect_predicate(" не потпиша со ") is None
    assert detect_predicate(" nuk nënshkroi ") is None
    # Plain cues still work, including Albanian "në" (= in), which is not a negation.
    assert detect_predicate(" ndodhet në ") == "located_in"
    assert detect_predicate(" потпиша со ") == "signed"


def test_cues_match_whole_words_only():
    assert detect_predicate(" wondered about ") is None
    assert detect_predicate(" fromage ") is None
    assert detect_predicate(" won against ") == "won"
    assert detect_predicate(" ја предводи ") == "leads"  # stem prefix still matches


# ---- lossless merge ----------------------------------------------------------


def test_merge_nodes_repoints_everything():
    with SessionLocal() as db:
        art = _article(db, 5, status="analyzed")
        c = EntityNode(canonical_text="skopje", label="LOC", mention_count=5, aliases=["Skopje"])
        v = EntityNode(canonical_text="shkup", label="LOC", mention_count=3, aliases=["Shkup"])
        x = EntityNode(canonical_text="ohrid", label="LOC", mention_count=1, aliases=["Ohrid"])
        db.add_all([c, v, x])
        db.flush()
        db.add_all(
            [
                Entity(article_id=art.id, text="Shkup", label="LOC", node_id=v.id,
                       normalized_text="shkup"),
                EntityEdge(node_a_id=min(c.id, x.id), node_b_id=max(c.id, x.id), weight=2),
                EntityEdge(node_a_id=min(v.id, x.id), node_b_id=max(v.id, x.id), weight=3),
                EntityEdge(node_a_id=min(c.id, v.id), node_b_id=max(c.id, v.id), weight=7),
                Relationship(subject_node_id=c.id, object_node_id=x.id, predicate="near",
                             article_id=art.id, confidence=0.4),
                Relationship(subject_node_id=v.id, object_node_id=x.id, predicate="near",
                             article_id=art.id, confidence=0.6),
                Relationship(subject_node_id=v.id, object_node_id=c.id, predicate="same",
                             article_id=art.id),
                WatchlistItem(node_id=v.id, note="watch"),
                AlertRule(name="r", entity_node_id=v.id),
                Story(title="s", entity_node_ids=[v.id, x.id, c.id]),
            ]
        )
        db.commit()
        cid, vid, xid = c.id, v.id, x.id

        assert merge_nodes(db, cid, [vid]) == 1
        db.commit()
        db.expire_all()

        assert db.get(EntityNode, vid) is None
        node = db.get(EntityNode, cid)
        assert node.mention_count == 8
        assert set(node.aliases) == {"Skopje", "Shkup"}
        mention = db.execute(select(Entity)).scalar_one()
        assert (mention.node_id, mention.normalized_text) == (cid, "skopje")
        edges = db.execute(select(EntityEdge)).scalars().all()
        assert [(e.node_a_id, e.node_b_id, e.weight) for e in edges] == [
            (min(cid, xid), max(cid, xid), 5)
        ]
        rels = db.execute(select(Relationship)).scalars().all()
        assert [(r.subject_node_id, r.object_node_id, r.confidence) for r in rels] == [
            (cid, xid, 0.6)
        ]
        assert db.get(WatchlistItem, cid).note == "watch"
        assert db.execute(select(AlertRule.entity_node_id)).scalar() == cid
        assert db.execute(select(Story.entity_node_ids)).scalar() == sorted([cid, xid])


def test_renormalize_merges_hyphen_variant(monkeypatch):
    import scripts.renormalize_entities as rn

    with SessionLocal() as db:
        old = EntityNode(canonical_text="northmacedonia", label="LOC", mention_count=2,
                         aliases=["North-Macedonia"])
        new = EntityNode(canonical_text="north macedonia", label="LOC", mention_count=5,
                         aliases=["North Macedonia"])
        lone = EntityNode(canonical_text="aljazeera", label="ORG", mention_count=1,
                          aliases=["Al-Jazeera"])
        db.add_all([old, new, lone])
        db.commit()
        new_id, lone_id = new.id, lone.id

    assert rn.renormalize() == (1, 1)
    assert rn.renormalize() == (0, 0)  # idempotent

    with SessionLocal() as db:
        keys = {n.canonical_text: (n.id, n.mention_count) for n in db.query(EntityNode)}
        assert keys == {"north macedonia": (new_id, 7), "al jazeera": (lone_id, 1)}
