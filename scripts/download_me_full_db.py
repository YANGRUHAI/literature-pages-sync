#!/usr/bin/env python3
"""Download me_graphrag.db (full GraphRAG database incl. embeddings) from Drive."""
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    service = build("drive", "v3", credentials=load_credentials(), cache_discovery=False)
    files = pick_latest_by_name(list_folder_files(
        service, resolve_layer_folder_id(service, TOPIC_FOLDER_ID, "03_GraphRAG产出")))
    meta = files.get("me_graphrag.db")
    if not meta:
        raise RuntimeError("me_graphrag.db not found in the Middle East Drive folder")
    print(f"Downloading me_graphrag.db ({meta.get('size', '?')} bytes)")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    download_file(service, meta["id"], args.output)
    print(f"Downloaded to {args.output} ({args.output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
