#!/usr/bin/env python
"""Build the SADEmma news-sentiment eval set (Macedonian + Albanian).

SADEmma 1.0 (Ivačič, Pelicon, Pollak, Purver, Koloski, 2024; CLARIN.SI
http://hdl.handle.net/11356/1987, CC BY-SA 4.0) labels news articles on a
3-point scale (positive / neutral / negative). For mk/sq it ships (URL, label)
pairs only, so this script fetches each article with the production extractor
(trafilatura -> newspaper4k -> BS4, SSRF-guarded) and falls back to the closest
Wayback Machine snapshot for dead links.

    python eval/fetch_sademma.py                       # download + fetch mk, sq
    python eval/fetch_sademma.py --zip SADEmma.zip     # use a local copy
    python eval/fetch_sademma.py --langs mk            # one language

Output: eval/data/sentiment/sademma.jsonl, one row per article that could be
fetched: {id, lang, source, url, label, title, text, fetched_via}. Article text
is third-party copyrighted content: it stays local (gitignored); only the
derived predictions/metrics are committed. Re-running skips rows already
fetched, so an interrupted run resumes.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.utils import provenance_header  # noqa: E402

SADEMMA_ZIP = "https://www.clarin.si/repository/xmlui/handle/11356/1987/allzip"
FILES = {"mk": "macedonia_SADEmma.tsv", "sq": "albanian_SADEmma.tsv",
         "sr": "serbian_SADEmma.tsv", "bs": "bosnian_SADEmma.tsv"}
LABELS = {"negative": "neg", "neutral": "neutral", "positive": "pos"}
OUT = ROOT / "eval" / "data" / "sentiment" / "sademma.jsonl"
MIN_CHARS = 200


def load_rows(zip_bytes: bytes, langs: list[str]) -> list[dict]:
    """Parse (url, label) rows for `langs` out of the SADEmma archive."""
    rows = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = {Path(n).name: n for n in zf.namelist()}
        for lang in langs:
            member = names.get(FILES[lang])
            if member is None:
                raise SystemExit(f"{FILES[lang]} not found in archive")
            text = zf.read(member).decode("utf-8-sig")
            for rec in csv.DictReader(io.StringIO(text), delimiter="\t"):
                url = (rec.get("sourceUrl") or "").strip()
                label = LABELS.get((rec.get("sentiment") or "").strip().lower())
                if url and label:
                    rows.append({
                        "id": f"sademma-{lang}-{hashlib.sha1(url.encode()).hexdigest()[:12]}",
                        "lang": lang,
                        "source": "sademma",
                        "url": url,
                        "label": label,
                    })
    return rows


def _extract(url: str, html: str) -> dict | None:
    from src.collector.extractor import (
        extract_with_bs4,
        extract_with_newspaper,
        extract_with_trafilatura,
    )

    return (
        extract_with_trafilatura(url, html)
        or extract_with_newspaper(url, html)
        or extract_with_bs4(html)
    )


def _wayback(url: str, timeout: float) -> str | None:
    """Raw HTML of the closest Wayback snapshot (id_ = no archive toolbar)."""
    q = "https://archive.org/wayback/available?url=" + urllib.parse.quote(url, safe="")
    with urllib.request.urlopen(q, timeout=timeout) as r:
        snap = json.load(r).get("archived_snapshots", {}).get("closest") or {}
    if not snap.get("available"):
        return None
    ts = snap["timestamp"]
    raw = f"https://web.archive.org/web/{ts}id_/{url}"
    from src.collector.extractor import _fetch_html

    return _fetch_html(raw)


def fetch_one(row: dict, timeout: float) -> dict:
    from src.collector.extractor import _fetch_html

    attempts = [
        ("live", lambda: _fetch_html(row["url"])),
        ("wayback", lambda: _wayback(row["url"], timeout)),
    ]
    errors = []
    for via, get_html in attempts:
        try:
            html = get_html()
            res = _extract(row["url"], html) if html else None
            text = (res or {}).get("content") or ""
            if len(text) >= MIN_CHARS:
                return {**row, "title": res.get("title") or "", "text": text, "fetched_via": via}
            errors.append(f"{via}: too short ({len(text)} chars)")
        except Exception as e:  # noqa: BLE001 - report and try the next source
            errors.append(f"{via}: {type(e).__name__}: {e}"[:200])
    return {**row, "error": "; ".join(errors)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--zip", help="local SADEmma zip (default: download from CLARIN.SI)")
    ap.add_argument("--langs", default="mk,sq", help=f"comma list of {sorted(FILES)}")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--timeout", type=float, default=20.0)
    args = ap.parse_args()
    langs = [x.strip() for x in args.langs.split(",") if x.strip()]

    if args.zip:
        data = Path(args.zip).read_bytes()
    else:
        print(f"Downloading {SADEMMA_ZIP}", file=sys.stderr)
        with urllib.request.urlopen(SADEMMA_ZIP, timeout=60) as r:
            data = r.read()
    rows = load_rows(data, langs)

    out = Path(args.out)
    done: dict[str, dict] = {}
    if out.exists():
        for line in out.read_text(encoding="utf-8").splitlines():
            obj = json.loads(line)
            if "id" in obj:
                done[obj["id"]] = obj
    todo = [r for r in rows if r["id"] not in done]
    print(f"{len(rows)} labelled rows, {len(done)} already fetched, {len(todo)} to fetch",
          file=sys.stderr)

    failed = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for n, res in enumerate(pool.map(lambda r: fetch_one(r, args.timeout), todo), 1):
            if "error" in res:
                failed.append(res)
            else:
                done[res["id"]] = res
            if n % 25 == 0:
                print(f"  {n}/{len(todo)} ({time.time() - t0:.0f}s)", file=sys.stderr)

    out.parent.mkdir(parents=True, exist_ok=True)
    order = {r["id"]: i for i, r in enumerate(rows)}
    with open(out, "w", encoding="utf-8") as f:
        f.write(json.dumps({"_provenance": provenance_header()}, ensure_ascii=False) + "\n")
        for r in sorted(done.values(), key=lambda r: order.get(r["id"], 1 << 30)):
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    report = out.with_suffix(".failed.jsonl")
    with open(report, "w", encoding="utf-8") as f:
        for r in failed:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    for lang in langs:
        total = sum(r["lang"] == lang for r in rows)
        got = sum(r["lang"] == lang for r in done.values())
        print(f"{lang}: {got}/{total} articles fetched", file=sys.stderr)
    print(f"Wrote {out} ({len(done)} rows); failures in {report}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
