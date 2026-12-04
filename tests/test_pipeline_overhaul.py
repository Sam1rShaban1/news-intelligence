"""Tests for the perf/accuracy overhaul: claiming, chunked NER, bulk graph writes."""

from datetime import datetime, timezone

from sqlalchemy import select

from src.db.models.article import Article
from src.db.models.entity import Entity
from src.db.models.entity_edge import EntityEdge
from src.db.models.entity_node import EntityNode
from src.db.models.source import Source
from src.db.session import SessionLocal
from src.nlp import ner
from src.nlp.graph import build_article_graph
from src.nlp.normalize import normalize_entity, normalize_text
from src.nlp.relations import build_relationships
from src.nlp.sentences import sentence_spans
from src.workers.claim import claim_batch

# ---- pure functions ---------------------------------------------------------


def test_sentence_spans_offsets_and_abbreviations():
    text = "The U.S. sent 6.3 million. It arrived!\nNext line"
    spans = sentence_spans(text)
    assert [s for _, _, s in spans] == [
        "The U.S. sent 6.3 million.",
        "It arrived!",
        "Next line",
    ]
    for start, end, s in spans:
        assert text[start:end] == s


def test_sentence_spans_repeated_sentence_gets_own_offset():
    text = "Same. Same."
    (s1, _, _), (s2, _, _) = sentence_spans(text)
    assert (s1, s2) == (0, 6)


def test_ner_chunks_cover_whole_text_with_correct_offsets():
    text = " ".join(f"Sentence number {i} is here." for i in range(400))
    chunks = ner._chunks(text, size=300)
    assert len(chunks) > 1
    for off, chunk in chunks:
        assert text[off : off + len(chunk)] == chunk
        assert len(chunk) <= 600
    assert chunks[-1][1].endswith("399 is here.")


def test_ner_resolve_overlaps_keeps_best_label_per_span():
    ents = [
        {"text": "Skopje", "label": "LOC", "start": 0, "end": 6, "confidence": 0.9},
        {"text": "Skopje", "label": "ORG", "start": 0, "end": 6, "confidence": 0.5},
        {"text": "Ohrid", "label": "LOC", "start": 10, "end": 15, "confidence": 0.7},
    ]
    out = ner._resolve_overlaps(ents)
    assert [(e["text"], e["label"]) for e in out] == [("Skopje", "LOC"), ("Ohrid", "LOC")]


def test_normalize_text_keeps_digits_but_entity_keys_do_not():
    assert normalize_text("COVID-19 во Скопје 2026") == "covid 19 vo skopje 2026"
    assert normalize_entity("skopje12") == "skopje"
    assert normalize_entity("north-macedonia") == "northmacedonia"  # persisted key format


# ---- DB-backed --------------------------------------------------------------


def _source(db) -> int:
    s = Source(name="OverhaulSrc", url="https://example.com/overhaul")
    db.add(s)
    db.flush()
    return s.id


def _article(db, sid, n, status="sentiment_done") -> Article:
    a = Article(
        source_id=sid,
        url=f"https://example.com/o/{n}",
        url_hash=f"overhaul{n}",
        title=f"t{n}",
        status=status,
        analyzed_at=datetime.now(timezone.utc),
    )
    db.add(a)
    db.flush()
    return a


def _claim(session, batch):
    return claim_batch(
        session,
        ready=["sentiment_done"],
        in_progress="ner_running",
        order_col="analyzed_at",
        batch_size=batch,
        zombie_timeout_minutes=5,
        max_retries=3,
    )


def test_claim_batch_is_exclusive_and_marks_in_progress():
    with SessionLocal() as db:
        sid = _source(db)
        for n in range(5):
            _article(db, sid, n)
        db.commit()

    with SessionLocal() as s1, SessionLocal() as s2:
        first = _claim(s1, 3)
        second = _claim(s2, 10)
        ids1, ids2 = {a.id for a in first}, {a.id for a in second}
        assert len(ids1) == 3 and len(ids2) == 2
        assert not ids1 & ids2
        assert all(a.status == "ner_running" and a.started_at for a in first + second)
        assert _claim(s1, 10) == []  # nothing left, none reclaimed before timeout


def test_build_article_graph_bulk_upsert_and_relationships():
    raw = [
        {"text": "Скопје", "label": "LOC", "start": 0, "end": 6, "confidence": 0.9},
        {"text": "Skopje", "label": "LOC", "start": 40, "end": 46, "confidence": 0.8},
        {"text": "Jane Doe", "label": "PER", "start": 10, "end": 18, "confidence": 0.9},
    ]
    with SessionLocal() as db:
        sid = _source(db)
        a1 = _article(db, sid, 100, status="ner_running")
        a2 = _article(db, sid, 101, status="ner_running")
        m1 = build_article_graph(db, a1.id, raw)
        m2 = build_article_graph(db, a2.id, raw)
        db.commit()

        assert m1 == m2 and set(m1) == {("skopje", "LOC"), ("jane doe", "PER")}
        skopje = db.get(EntityNode, m1[("skopje", "LOC")])
        db.refresh(skopje)
        # Two surface forms per article x two articles.
        assert skopje.mention_count == 4
        assert set(skopje.aliases) == {"Скопје", "Skopje"}
        edge = db.execute(select(EntityEdge)).scalar_one()
        assert edge.weight == 2
        assert db.query(Entity).filter(Entity.article_id == a1.id).count() == 3

        text = "Jane Doe met with officials in Skopje today."
        ents = [
            {"text": "Jane Doe", "label": "PER", "start": 0, "end": 8, "confidence": 0.9},
            {"text": "Skopje", "label": "LOC", "start": 31, "end": 37, "confidence": 0.9},
        ]
        assert build_relationships(db, a1.id, ents, text, node_map=m1) == 1
        assert build_relationships(db, a1.id, ents, text) == 1  # lookup path
