#!/usr/bin/env python3
"""Download the Drive files needed to build the Middle East D1 import."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from googleapiclient.discovery import build

from sync_drive_to_pages import (
    download_file,
    list_folder_files,
    load_credentials,
    pick_latest_by_name,
    resolve_layer_folder_id,
)

TOPIC_FOLDER_ID = "1to2zAmb3zlPWHYNMvfFXzMm4vxv1Eh-k"
MUSE_OUTPUT_FOLDER_ID = "1udCCl9WbDpQiutpZqadkmDhnoaZZQjyf"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    service = build("drive", "v3", credentials=load_credentials(), cache_discovery=False)
    site_files = pick_latest_by_name(list_folder_files(
        service, resolve_layer_folder_id(service, TOPIC_FOLDER_ID, "01_网站源码")))
    corpus_files = pick_latest_by_name(list_folder_files(
        service, resolve_layer_folder_id(service, TOPIC_FOLDER_ID, "02_语料母本")))
    topic_files = {**corpus_files, **site_files}
    output_files = pick_latest_by_name(list_folder_files(service, MUSE_OUTPUT_FOLDER_ID))

    wanted: dict[str, dict] = {}
    for name, meta in topic_files.items():
        if name == "middle_east_literature_tag_web.html" or (
            name.startswith("corpus_data_part") and name.endswith(".json.gz")
        ):
            wanted[name] = meta
    for name in ("missing_relations.jsonl", "communities_polished.json"):
        if name in output_files:
            wanted[name] = output_files[name]

    required = {
        "middle_east_literature_tag_web.html",
        "missing_relations.jsonl",
        "communities_polished.json",
    }
    missing = sorted(required - wanted.keys())
    corpus_parts = [name for name in wanted if name.startswith("corpus_data_part")]
    if missing or not corpus_parts:
        raise RuntimeError(f"Missing D1 source files: {missing}; corpus_parts={corpus_parts}")

    for name, meta in sorted(wanted.items()):
        dest = args.output_dir / name
        print(f"Downloading {name} ({meta.get('size', '?')} bytes)")
        download_file(service, meta["id"], dest)
    print(f"Downloaded {len(wanted)} files to {args.output_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
