"""Sentiment model swap + eval harness: label mapping, metrics, SADEmma parsing."""

import io
import zipfile

import pytest

from eval.fetch_sademma import load_rows
from eval.run_sentiment import bootstrap_ci, load_dataset, parse_models, production_text, scores
from eval.sample_sentiment import capped_sample
from src.nlp.sentiment_onnx import resolve_label_indices


def test_label_indices_default_order():
    assert resolve_label_indices(None, 3) == {"neg": 0, "neutral": 1, "pos": 2}


@pytest.mark.parametrize(
    "id2label,expected",
    [
        ({"0": "negative", "1": "neutral", "2": "positive"}, {"neg": 0, "neutral": 1, "pos": 2}),
        ({"0": "POSITIVE", "1": "NEGATIVE", "2": "NEUTRAL"}, {"pos": 0, "neg": 1, "neutral": 2}),
        ({0: "Neutral", 1: "Positive", 2: "Negative"}, {"neutral": 0, "pos": 1, "neg": 2}),
    ],
)
def test_label_indices_from_config(id2label, expected):
    assert resolve_label_indices(id2label, 3) == expected


def test_label_indices_unknown_names_fall_back_or_fail():
    assert resolve_label_indices({"0": "LABEL_0", "1": "LABEL_1", "2": "LABEL_2"}, 3) == {
        "neg": 0, "neutral": 1, "pos": 2,
    }
    with pytest.raises(ValueError):
        resolve_label_indices({"0": "LABEL_0", "1": "LABEL_1"}, 2)


def test_scores_macro_f1_and_accuracy():
    gold = ["neg", "neg", "neutral", "pos"]
    pred = ["neg", "neutral", "neutral", "pos"]
    s = scores(gold, pred)
    assert s["accuracy"] == 0.75
    assert s["f1_pos"] == 1.0
    assert round(s["f1_neg"], 4) == round(2 / 3, 4)
    assert round(s["macro_f1"], 4) == round((2 / 3 + 2 / 3 + 1.0) / 3, 4)


def test_bootstrap_ci_brackets_point_estimate_and_is_seeded():
    gold = ["neg", "neutral", "pos"] * 20
    pred = ["neg", "neutral", "neutral"] * 20
    lo, hi = bootstrap_ci(gold, pred, n=200, seed=1)
    assert lo <= scores(gold, pred)["macro_f1"] <= hi
    assert (lo, hi) == bootstrap_ci(gold, pred, n=200, seed=1)


def test_sademma_tsv_parsing():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "macedonia_SADEmma.tsv",
            "sourceUrl\tsentiment\nhttps://a.mk/1\tnegative\nhttps://a.mk/2\tneutral\n"
            "https://a.mk/3\tpositive\n\tneutral\nhttps://a.mk/4\tunknown\n",
        )
    rows = load_rows(buf.getvalue(), ["mk"])
    assert [(r["url"], r["label"], r["lang"]) for r in rows] == [
        ("https://a.mk/1", "neg", "mk"),
        ("https://a.mk/2", "neutral", "mk"),
        ("https://a.mk/3", "pos", "mk"),
    ]
    assert len({r["id"] for r in rows}) == 3


def test_dataset_skips_unlabelled_and_duplicates(tmp_path):
    p = tmp_path / "d.jsonl"
    p.write_text(
        '{"_provenance": {}}\n'
        '{"id": "a", "lang": "tr", "label": "pos", "title": "T", "text": "body"}\n'
        '{"id": "b", "lang": "tr", "label": null, "title": "T", "text": "body"}\n'
        '{"id": "a", "lang": "tr", "label": "neg", "title": "T", "text": "body"}\n',
        encoding="utf-8",
    )
    rows = load_dataset([p])
    assert [(r["id"], r["label"]) for r in rows] == [("a", "pos")]
    assert production_text(rows[0]) == "T. body"  # same text production scores


def test_parse_models_presets_and_custom():
    assert parse_models(["current", "x=/tmp/m"]) == [("current", "current"), ("x", "/tmp/m")]
    assert parse_models(["horizon-base"])[0][1].startswith("hf:Horizon-Labs/")


def test_capped_sample_respects_source_share():
    import random

    recs = [(i, "big") for i in range(50)] + [(i, f"s{i}") for i in range(50, 60)]
    picked = capped_sample(recs, 20, 0.25, random.Random(0))
    assert len(picked) == 15  # 5 from "big" + all 10 singletons
    assert sum(src == "big" for _, src in picked) == 5


def test_predict_keeps_input_order_when_batching_by_length():
    """Length-sorted batching must map results back to the right input."""
    import numpy as np

    from src.nlp.sentiment_onnx import OnnxSentimentModel

    class Enc:
        def __init__(self, text):
            self.ids = list(range(1, len(text.split()) + 1))  # 0 is the pad id

    class Tok:
        def encode_batch(self, texts, add_special_tokens=True):
            return [Enc(t) for t in texts]

    class Inp:
        name = "input_ids"

    class Sess:
        def get_inputs(self):
            return [Inp()]

        def run(self, _out, feeds):
            # Positive iff the row has more than 3 real (non-pad) tokens.
            lens = (feeds["input_ids"] != 0).sum(axis=1)
            return [np.array([[0.0, 0.0, 5.0] if n > 3 else [5.0, 0.0, 0.0] for n in lens])]

    m = OnnxSentimentModel.__new__(OnnxSentimentModel)
    m.session, m.tokenizer, m.pad_id = Sess(), Tok(), 0
    m.labels = {"neg": 0, "neutral": 1, "pos": 2}
    texts = ["a b c d e f", "a", "", "a b c d", "a b"]
    labels = [r["label"] for r in m.predict(texts, max_batch=2)]
    assert labels == ["pos", "neg", "neutral", "pos", "neg"]
