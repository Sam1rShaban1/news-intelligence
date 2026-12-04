#!/usr/bin/env python
"""Merge canonical entity nodes that resolve to the same Wikidata entity.

Cross-lingual synonyms (e.g. `shkup` / `skopje`) never share a surface form, so
the fuzzy `merge_entities.py` cannot merge them. Once both nodes are linked to
the same Wikidata Q-id (via `scripts/link_wikidata.py`) they are collapsed onto
the highest-mention node. The scheduler already runs this after every linking
pass; this script is the manual entry point.

Run with DRY_RUN=1 to preview.
"""

import logging
import os
import sys

from src.workers.merge_wikidata import run_merge_wikidata

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

if __name__ == "__main__":
    run_merge_wikidata(dry_run=os.environ.get("DRY_RUN") == "1")
    sys.exit(0)
