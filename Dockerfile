FROM python:3.14-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

# Every service command is `python -m ...` / `python scripts/...`, so the
# entrypoint must apply to ALL build targets (vps and pi alike).
ENTRYPOINT ["python"]

# System deps for newspaper4k, lxml, psycopg2, healthchecks
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev libxml2-dev libxslt1-dev curl \
    && rm -rf /var/lib/apt/lists/*

# Install core Python deps from a compiled, fully-pinned lockfile (reproducible
# builds; see requirements/). NOTE: this intentionally omits the heavy ML stack
# (onnxruntime / gliner2-onnx / tokenizers / pgvector) so the image stays small
# and buildable on a Raspberry Pi. The heavy deps are added only in `vps`.
COPY pyproject.toml requirements/base.lock /tmp/
RUN pip install --no-cache-dir -r /tmp/base.lock


COPY . .

# ---- pi: lightweight tier (no heavy ML) ----
# Heavy features self-disable via the FEATURE_* flags in config/settings.py when
# their libraries are absent, so this image runs the full fetch/extract/sentiment
# pipeline on a Pi 4B without ONNX or pgvector.
FROM base AS pi
# Run as a non-root user in the final image.
RUN useradd -m -u 10001 -s /usr/sbin/nologin app
USER app

# ---- vps: full tier (default build target) ----
# Embeddings + multilingual NER + baked ONNX sentiment model + PDF export.
# Use `docker compose build --target pi` for a Raspberry Pi.
FROM base AS vps
COPY requirements/vps.lock /tmp/vps.lock
RUN pip install --no-cache-dir -r /tmp/vps.lock

# Bake the multilingual ONNX sentiment model (int8, ~641 MB):
# Horizon-Labs/multilingual-sentiment-base (mmBERT-base, Apache-2.0), chosen on
# eval/run_sentiment.py (SADEmma mk/sq news: macro-F1 0.65 vs 0.26 for the
# previous twitter-xlm-roberta). Pinned to a commit and verified by sha256 at
# build time (supply-chain hardening). config.json carries the class order.
ARG SENTIMENT_REPO=Horizon-Labs/multilingual-sentiment-base
ARG SENTIMENT_REVISION=527798bdff86b0e3edf1df2a61361879ca41e7ec
ARG MODEL_ONNX_SHA256=a8076cdb7c6c19de136036ee72f2475f822b622d2162c0798687fcde0b907fc7
ARG TOKENIZER_SHA256=f34b44a6dc8a0eef651bfa10e8325057530152606a69d9c3b6ae02efb1558f0a
ARG CONFIG_SHA256=ba605d60a7e1b2036c12ed44acf8e865cbf346f5717905ff4fc906a454eaeb07
RUN mkdir -p /app/models && \
    base="https://huggingface.co/${SENTIMENT_REPO}/resolve/${SENTIMENT_REVISION}" && \
    curl -fsSL "${base}/onnx/model_quantized.onnx" -o /app/models/sentiment.onnx && \
    curl -fsSL "${base}/tokenizer.json" -o /app/models/sentiment_tokenizer.json && \
    curl -fsSL "${base}/config.json" -o /app/models/sentiment_config.json && \
    echo "${MODEL_ONNX_SHA256}  /app/models/sentiment.onnx" | sha256sum -c - && \
    echo "${TOKENIZER_SHA256}  /app/models/sentiment_tokenizer.json" | sha256sum -c - && \
    echo "${CONFIG_SHA256}  /app/models/sentiment_config.json" | sha256sum -c - && \
    chmod -R a+rX /app/models

# Run as a non-root user in the final image.
RUN useradd -m -u 10001 -s /usr/sbin/nologin app
USER app
