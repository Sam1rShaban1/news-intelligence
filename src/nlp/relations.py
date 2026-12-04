"""relationship extraction — typed subject→predicate→object triples.

Phase 3c of the knowledge graph. Unlike `entity_edges` (which captures every
co-occurrence for network viz), `relationships` stores only *typed* triples where
a relation keyword was detected between two entities in the same sentence
e.g. "X appointed Y" -> (X, appointed, Y). Lightweight, no extra model — safe
for the Pi CPU. Cue phrases cover en/mk/sq/tr; anything unmatched degrades to
no typed triple (the co-occurrence edge still captures the connection).

Known limits of a cue-phrase extractor: passive voice reverses subject/object,
and long-distance or multi-clause structure is not parsed. Explicit negation /
denial between the entities ("A denied that it acquired B") suppresses the
triple.
"""

import logging
import re
from itertools import combinations

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.db.models.entity_node import EntityNode
from src.db.models.relationship import Relationship
from src.nlp.normalize import normalize_entity, normalize_text
from src.nlp.sentences import sentence_spans, split_sentences  # noqa: F401 (re-export)

logger = logging.getLogger(__name__)


# English cue-phrase -> normalized predicate.
RELATION_LEXICON: dict[str, str] = {
    "appointed": "appointed",
    "named": "appointed",
    "elected": "elected",
    "chose": "appointed",
    "selected": "appointed",
    "leads": "leads",
    "heads": "leads",
    "directs": "leads",
    "runs": "leads",
    "manages": "leads",
    "founded": "founded",
    "established": "founded",
    "created": "founded",
    "launched": "founded",
    "started": "founded",
    "born in": "born_in",
    "native of": "born_in",
    "from": "from",
    "located in": "located_in",
    "situated": "located_in",
    "based in": "located_in",
    "capital of": "located_in",
    "said": "stated",
    "stated": "stated",
    "announced": "stated",
    "declared": "stated",
    "reported": "stated",
    "owns": "owns",
    "acquired": "owns",
    "bought": "owns",
    "purchased": "owns",
    "supports": "supports",
    "backed": "supports",
    "endorsed": "supports",
    "criticized": "criticized",
    "attacked": "criticized",
    "condemned": "criticized",
    "met with": "met_with",
    "meeting with": "met_with",
    "talks with": "met_with",
    "signed": "signed",
    "agreed": "signed",
    "won": "won",
    "defeated": "won",
    "married": "married",
    # --- Macedonian (transliterated, normalized) ---
    "imenova": "appointed", "izbra": "appointed", "izbran": "appointed",
    "naznachi": "appointed",
    "rakovodi": "leads", "upravuva": "leads", "predvod": "leads",
    "osnova": "founded", "sozdade": "founded", "formira": "founded",
    "se naogja vo": "located_in", "smesten vo": "located_in", "glaven grad na": "located_in",
    "izjavi": "stated", "objavi": "stated", "izreche": "stated",
    "poseduva": "owns", "kupi": "owns",
    "poddrzhuva": "supports", "potkrepuva": "supports",
    "kritikuva": "criticized", "napadna": "criticized",
    "se sretna so": "met_with", "razgovara so": "met_with",
    "potpisha": "signed", "se dogovori": "signed",
    "pobedi": "won", "pobednik": "won",
    "se vencha": "married", "se ozheni": "married",
    # --- Albanian (diacritic-folded) ---
    "emeroi": "appointed", "zgjodhi": "appointed", "zgjedhur": "appointed",
    "udheheq": "leads", "drejton": "leads",
    "themeloi": "founded", "krijoi": "founded",
    "ndodhet ne": "located_in", "kryeqytet i": "located_in",
    "deklaroi": "stated", "njoftoi": "stated",
    "zoteron": "owns", "bleu": "owns",
    "mbrojt": "supports", "mbeshtet": "supports",
    "kritikoi": "criticized", "sulmoi": "criticized", "denoncoi": "criticized",
    "u takua me": "met_with", "bisedoi me": "met_with",
    "nenshkroi": "signed", "u marrevesh": "signed",
    "fitoi": "won",
    "u martua": "married",
    # --- Turkish (diacritic-folded) ---
    "atadi": "appointed", "secti": "appointed", "gorevlendirdi": "appointed",
    "yonetir": "leads", "liderlik": "leads",
    "kurdu": "founded", "olusturdu": "founded",
    "yer alir": "located_in", "baskenti": "located_in",
    "acikladi": "stated", "duyurdu": "stated", "belirtti": "stated",
    "satin aldi": "owns",
    "destekliyor": "supports", "destekledi": "supports",
    "elestirdi": "criticized", "saldirdi": "criticized",
    "gorustu": "met_with", "gorusme": "met_with",
    "imzaladi": "signed", "anlasti": "signed",
    "kazandi": "won", "maglup": "won",
    "evlendi": "married",
}

# Stems that must match as word prefixes (inflected forms follow); every other
# phrase must match whole words so "won" does not fire inside "wonder".
_STEM_PREFIXES = {
    "predvod", "udheheq", "mbrojt", "mbeshtet", "u marrevesh", "liderlik", "maglup",
}


def _phrase_pattern(p: str) -> str:
    return re.escape(p) + ("" if p in _STEM_PREFIXES else r"\b")


# Longest phrases first so "meeting with" wins over "with".
_SORTED_PHRASES = sorted(RELATION_LEXICON.keys(), key=len, reverse=True)
_PHRASE_RE = re.compile(
    r"\b(?:" + "|".join(_phrase_pattern(p) for p in _SORTED_PHRASES) + ")", re.IGNORECASE
)

# Negation / denial cues, matched on the ORIGINAL (lowercased) text: in
# normalized form Macedonian "не" and Albanian "në" (= "in") would collide.
# Turkish verb negation is a suffix (-me/-ma) and is not covered.
_NEGATION_RE = re.compile(
    r"\b(?:not|never|no|nor|neither|cannot|denied|denies|deny|denying|refused|"
    r"refuses|rejected|rejects|dismissed|"
    r"не|нема|никогаш|негира|негираше|негираат|одби|одбија|демантира|демантираше|"
    r"nuk|jo|kurrë|kurre|mohoi|mohon|mohuan|hodhi poshtë|"
    r"değil|degil|yalanladı|yalanladi|reddetti|inkar)\b"
    r"|n['’]t\b|\bs['’]",
    re.IGNORECASE,
)


def is_negated(between_text: str) -> bool:
    return bool(_NEGATION_RE.search((between_text or "").lower()))


def detect_predicate(between_text: str) -> str | None:
    """Return a normalized predicate if a cue phrase is found, else None.

    The text is normalized (Cyrillic->Latin, diacritic fold) first so MK/SQ/TR
    cue phrases in the lexicon match original-script text.
    """
    norm = normalize_text(between_text or "")
    m = _PHRASE_RE.search(norm)
    if not m or is_negated(between_text):
        return None
    key = m.group(0).lower()
    return RELATION_LEXICON.get(key) or next(
        RELATION_LEXICON[p] for p in _STEM_PREFIXES if key.startswith(p)
    )


def build_relationships(
    session,
    article_id: int,
    raw_entities: list[dict],
    text: str,
    node_map: dict[tuple[str, str], int] | None = None,
) -> int:
    """
    Extract typed triples from `raw_entities` using sentence context.

    For each sentence, entities whose span falls inside it are paired; if a
    relation cue phrase appears between the two entities, a `Relationship` row
    is stored (subject = earlier entity, object = later entity).

    `node_map` is the {(canonical, label): node_id} returned by
    `build_article_graph`; when omitted, nodes are looked up in one query.

    Returns the number of distinct typed triples found. Idempotent: the
    article's previous triples are replaced.
    """
    session.execute(Relationship.__table__.delete().where(Relationship.article_id == article_id))
    keyed = []
    for ent in raw_entities:
        t = (ent.get("text") or "").strip()
        if not t or ent.get("start") is None:
            continue
        label = (ent.get("label") or "MISC").upper()
        keyed.append(((normalize_entity(t, label)[:500], label), ent))

    if node_map is None:
        node_map = _lookup_nodes(session, {k for k, _ in keyed})

    mentions = sorted(
        (
            {
                "node_id": node_map[key],
                "start": ent["start"],
                "end": ent.get("end") if ent.get("end") is not None else ent["start"],
                "conf": ent.get("confidence") or 0.0,
            }
            for key, ent in keyed
            if key in node_map
        ),
        key=lambda m: m["start"],
    )

    triples: dict[tuple[int, int, str], float] = {}
    for s_start, s_end, _ in sentence_spans(text):
        in_sent = [m for m in mentions if s_start <= m["start"] < s_end]
        for a, b in combinations(in_sent, 2):
            if b["start"] < a["end"] or a["node_id"] == b["node_id"]:
                continue  # overlapping spans / self-relation
            predicate = detect_predicate(text[a["end"] : b["start"]])
            if not predicate:
                continue
            key = (a["node_id"], b["node_id"], predicate)
            conf = round(min(a["conf"], b["conf"], 1.0) * 0.8, 3)
            triples[key] = max(conf, triples.get(key, 0.0))

    if triples:
        stmt = pg_insert(Relationship).values(
            [
                {
                    "subject_node_id": s,
                    "object_node_id": o,
                    "predicate": p,
                    "article_id": article_id,
                    "confidence": c,
                    "method": "keyword",
                }
                for (s, o, p), c in sorted(triples.items())
            ]
        ).on_conflict_do_nothing(
            index_elements=["subject_node_id", "object_node_id", "predicate", "article_id"]
        )
        session.execute(stmt)
    return len(triples)


def _lookup_nodes(session, keys: set[tuple[str, str]]) -> dict[tuple[str, str], int]:
    if not keys:
        return {}
    rows = session.execute(
        select(EntityNode.id, EntityNode.canonical_text, EntityNode.label).where(
            tuple_(EntityNode.canonical_text, EntityNode.label).in_(list(keys))
        )
    ).all()
    return {(r.canonical_text, r.label): r.id for r in rows}
