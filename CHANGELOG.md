# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Sentiment model is swappable via settings (`NEWS_SENTIMENT_MODEL_PATH`,
  `NEWS_SENTIMENT_TOKENIZER_PATH`, `NEWS_SENTIMENT_CONFIG_PATH`,
  `NEWS_SENTIMENT_MAX_TOKENS`); class order is read from the model's
  `config.json`.
- News sentiment benchmark (`eval/fetch_sademma.py`, `eval/sample_sentiment.py`,
  `eval/run_sentiment.py`, `eval/sentiment_guideline.md`) on SADEmma 1.0 (mk, sq)
  plus in-house tr/en sets. First results: the current model scores macro-F1
  0.26 on full articles (near-always neutral); Horizon-Labs
  multilingual-sentiment-base scores 0.65.

### Changed
- **Sentiment model is now Horizon-Labs/multilingual-sentiment-base** (mmBERT,
  int8 ONNX, Apache-2.0, pinned revision + sha256), 512 tokens, batch 4,
  length-sorted batches, ONNX Runtime memory arena off. The `worker` container
  limit is raised to 2 GB. **After deploying:** `docker compose run --rm worker
  scripts/rescore_articles.py --only sentiment,stories`.
### Fixed
- **`:latest` pointed at the pi image.** `docker/metadata-action` has no
  `latest` input, so `latest: false` was ignored and the semver rule tagged every
  backend job `latest`; the multi-arch pi build finished last and won. VPS
  deployments following `latest` silently ran without NER, the sentiment
  transformer or the embedding model. The flag now lives in `flavor`.
- **NER marked articles `analyzed` with no entities when its model was
  missing.** The NER service no longer claims work if the model cannot load.
- **Embeddings worker stored hashing-fallback vectors** when fastembed was
  missing. It now refuses unless `NEWS_EMBEDDINGS_ALLOW_HASHING=true`.

**Repair after deploying the VPS image:**
`scripts/repair_pipeline.py --ner --embeddings` (requeue entity-less articles,
recompute embeddings), then `scripts/rescore_articles.py` (sentiment).

Graph integrity fixes from an external review. **After deploying:** run
`DRY_RUN=1 docker compose run --rm worker scripts/renormalize_entities.py`,
check the plan, then run it without `DRY_RUN`.

### Fixed
- **Graph counts inflated on re-processing.** Re-running NER on an article added
  its node mention counts and edge weights again. The previous contribution is now
  retracted first, and the article's relationship triples are replaced.
- **Slow NER claims could be written twice.** If extraction outlived the zombie
  timeout and another replica reclaimed the article, both wrote it. The worker now
  re-checks its claim under a row lock before writing.
- **Duplicate stories under concurrency.** Story find-or-create is serialized with
  a transaction-scoped advisory lock.
- **Merges silently deleted data.** All FKs to `entity_nodes` cascade; the
  similarity merge dropped relationships, watchlist entries and alert rules of
  merged nodes, and the Wikidata merge also orphaned mentions and could fail on
  duplicate edges. All merge paths now use one lossless `merge_nodes`.
- **Negated relations.** "A denied that it acquired B" no longer yields
  `A → owns → B`; cue phrases match whole words ("won" no longer fires on
  "wonder"); Macedonian cues `potpisha`, `naznachi`, `se ozheni`, `potkrepuva`,
  `sozdade` were misspelled and never matched.
- **Normalization vs docs.** `north-macedonia` now normalizes to
  `north macedonia` as documented (was `northmacedonia`), so hyphenated and
  spaced spellings share one node. `scripts/renormalize_entities.py` re-keys
  existing nodes.

### Changed
- CI enforces a minimum backend coverage of 50%.
- `scripts/merge_by_wikidata.py` is a thin wrapper over the scheduler's merge.


## [0.1.3] — 2026-12-04

Pipeline accuracy + throughput overhaul. **After deploying:** run
`alembic upgrade head` (migration 015), then
`docker compose run --rm worker scripts/rescore_articles.py` once.

### Fixed
- **Workers spun a CPU core each.** Idle waits were `while not flag: pass` and
  "sleep" loops that never slept; the fetch loop re-downloaded every feed
  back-to-back on top of the scheduler. All waits now block on the shutdown
  event; feed discovery runs only on the scheduler (`scan_interval_minutes`).
- **NER replicas could double-process articles.** Claims are now a single
  `UPDATE … WHERE id IN (SELECT … FOR UPDATE SKIP LOCKED) RETURNING` that marks
  the whole batch in progress atomically (`src/workers/claim.py`).
- **English/Albanian headlines tagged Turkish.** The Turkish cue regex contained
  ASCII `I` instead of `İ`; any title with a capital I became `tr`. Detection
  now also uses the article lead, not just the title.
- **newspaper4k never ran.** `Article.set_html` does not exist in newspaper4k
  0.9, so every article silently fell back to the crude BS4 extractor.
- **Semantic search used a hash, not a model.** The fastembed import named a
  non-existent class and fastembed was not installed, so all embeddings were
  the MD5 hashing fallback.
- `scripts/backfill_search_vector.py` looped forever (no paging cursor).
- `/health` returned 500 (not 503) when the database was down, because the
  count queries ran outside the connectivity check.

### Changed
- Extraction: trafilatura → newspaper4k → BS4, from a single fetch, honouring
  the response charset; extracted publish dates fill missing feed dates.
- NER: whole article processed in sentence-aligned ~1.2k-char windows (was a
  hard 5000-char cut that dropped ~9% of gold entities); overlapping spans
  resolved to one label; `event` label dropped (0 TP / 65 FP in eval);
  labels/threshold configurable (`NEWS_NER_LABELS`, `NEWS_NER_THRESHOLD`).
- Graph writes are set-based: one node upsert, one mention insert, one edge
  upsert per article (was one query per entity and per entity pair); counters
  increment in SQL so concurrent replicas do not lose updates.
- Sentiment: batched padded ONNX inference; title included; score is now
  `P(pos) − P(neg)` (continuous, so averages are meaningful).
- Search vectors keep digits (`2026`, `g7`); entity keys are unchanged.
- Alerts keyword rules match the normalized search vector (cross-script,
  whole-word) instead of `ILIKE '%term%'`.
- Embeddings: fastembed `paraphrase-multilingual-MiniLM-L12-v2`, batched,
  model loaded once per process; semantic search uses a pgvector HNSW index
  when the extension exists (VPS), lean brute force otherwise (Pi).
- `/health` now reports the article count per pipeline status, so a stalled
  stage is visible from the endpoint.

### Security
- Patched pins flagged by pip-audit: brotli 1.2.1, certifi 2026.11.20,
  filelock 4.3.2, lxml-html-clean 0.4.7, pillow 13.0.0, soupsieve 4.1.4.
- UI toolchain Dependabot alerts: vite 8.4.1, vitest 4.1.12, source-map-js
  1.3.0; tinypool removed from the tree.

### Removed
- `src/main.py`, the in-worker fetch loop, `scripts/redetect_language.py` and
  `scripts/backfill_search_vector.py` (both replaced by
  `scripts/rescore_articles.py`), unused httpx client, nltk dependency (and its pip-audit exception
  PYSEC-2026-3740).

## [0.1.2] — 2026-08-30

Production readiness hardening patch.

### Added
- **SSRF guard regression test** — verifies the feed-URL safety check blocks
  non-http(s) and internal/loopback targets.
- **Migration drift guard** — a test that fails CI if the SQLAlchemy models and
  Alembic migrations ever fall out of sync.
- **Frontend typecheck + smoke tests** — Vitest suite and `pnpm typecheck`
  wired into CI.
- **Multi-arch container images** — the `pi` and frontend images are now built
  for `linux/arm64` in addition to `linux/amd64`, and all images are published
  to GHCR on every `v*` release tag (with `v`-prefixed tags so compositional
  `NI_IMAGE_TAG=v0.1.2` pinning works as documented).

### Changed
- CI `pip-audit` is now blocking (no new vulnerable dependencies).
- SQL interval clauses in the ingest and NER workers use bound parameters
  instead of f-strings (SQL-injection hygiene).
- Worker timing configuration values are coerced to integers at startup.
- Frontend adds a favicon and a soft logo drop shadow.

### Security
- No new attack surface; the SSRF guard, non-root containers, pinned
  dependencies, and constant-time API-key compare from earlier releases remain
  in place.

## [0.1.0] — 2026-08-23

First public release of News Intelligence — a self-hosted, multilingual news
intelligence platform for North Macedonia (MK / SQ / EN / TR).

### Added
- **Multilingual ingestion** — RSS/Atom feeds across 4 languages, article-text
  extraction, and URL-based de-duplication.
- **Sentiment analysis** — multilingual XLM-RoBERTa sentiment served as an ONNX
  model, with a VADER/lexicon fallback for speed or when the model is absent.
- **Multilingual NER** — GLiNER2 (ONNX) entity extraction (PER/ORG/LOC/MISC)
  across all four languages without per-language models.
- **Knowledge graph** — canonical entity nodes, co-occurrence edges, relationship
  triples, and **story** (event) clustering.
- **Full-text search** — lexical search with cross-script support (Macedonian
  Cyrillic transliterated to Latin).
- **REST API** — articles, search, analytics, sentiment, entities, graph,
  stories, sources, alerts, watchlist, and export endpoints.
- **React frontend** — Overview, Explore, Sentiment, Entities, Graph, Stories,
  Sources, Watchlist, and Alerts views, served by nginx.
- **Watchlist + alert rules** — track entities and define keyword / entity /
  language / sentiment-threshold alerts (surfaced in-app on the Alerts page).
- **Exports** — CSV/JSON article/search/story export and server-side PDF export.
- **Semantic search + embeddings** (optional, `vps` tier, pgvector-backed).
- **Horizontal NER scaling** — run multiple `ner` replicas via
  `docker compose up --scale ner=N`; the service claims work with a Postgres
  row lock so replicas never double-process. Env-tunable batch size, poll
  interval, and ONNX thread caps.

### Security
- Postgres and the API are published on `127.0.0.1` by default; only the
  frontend is reachable from the host network.
- Optional `NEWS_API_KEY` (constant-time compare); the nginx frontend injects it
  into proxied `/api` requests so the browser never holds the secret.
- Containers run as a non-root `app` user.
- The baked sentiment model is verified against a pinned `sha256` at build time.
- User-supplied feed URLs are validated by an SSRF guard (blocks non-http(s) and
  internal/loopback addresses).
- Reproducible builds via compiled, fully-pinned dependency lockfiles
  (`requirements/base.lock`, `requirements/vps.lock`); Dependabot enabled.

### Notes
- Alerts are **in-app only** in this release — there is no email/Slack/push
  delivery yet; alert rules are evaluated and shown on the Alerts page.
- Translation between the four languages is not performed; articles are analysed
  in their original language.

[0.1.0]: https://github.com/Sam1rShaban1/news-intelligence/releases/tag/v0.1.0
[0.1.2]: https://github.com/Sam1rShaban1/news-intelligence/releases/tag/v0.1.2
[0.1.3]: https://github.com/Sam1rShaban1/news-intelligence/releases/tag/v0.1.3
