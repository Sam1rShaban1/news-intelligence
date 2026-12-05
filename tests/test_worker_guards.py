"""Workers must not consume or corrupt data when their model is missing."""

from config.settings import settings
from src.db.models.article import Article
from src.db.models.source import Source
from src.db.session import SessionLocal
from src.workers import embeddings_service, ner_service
from src.workers.lifecycle import WorkerConfig


def _article(status: str) -> int:
    with SessionLocal() as db:
        s = Source(name="G", url="https://example.com/g")
        db.add(s)
        db.flush()
        a = Article(source_id=s.id, url="https://example.com/g/1", url_hash="g1",
                    title="t", content="Jane Doe visited Skopje.", status=status)
        db.add(a)
        db.commit()
        return a.id


def test_ner_does_not_claim_without_model(monkeypatch):
    aid = _article("sentiment_done")
    monkeypatch.setattr(ner_service, "model_available", lambda: False)
    assert ner_service.run_ner_cycle(WorkerConfig(poll_interval=1)) == 0
    with SessionLocal() as db:
        assert db.get(Article, aid).status == "sentiment_done"


def test_embeddings_refuse_hashing_fallback_by_default(monkeypatch):
    aid = _article("analyzed")
    monkeypatch.setattr(settings, "embeddings_allow_hashing", False)
    monkeypatch.setattr(embeddings_service, "get_embedder",
                        lambda: type("H", (), {"name": "hashing"})())
    assert embeddings_service.run_embeddings_cycle(WorkerConfig(poll_interval=1)) == 0
    with SessionLocal() as db:
        assert db.get(Article, aid).embedding is None
