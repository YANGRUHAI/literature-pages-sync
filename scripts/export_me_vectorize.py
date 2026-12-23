#!/usr/bin/env python3
"""Export local bge-m3 embeddings as Vectorize NDJSON upsert files.

Vectorize is optional. With 79,562 x 1024 dimensions it exceeds Vectorize
Free storage/query allowances, so only enable it after checking the current
Cloudflare pricing for the account.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import struct
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-db", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--model", default="baai/bge-m3")
    parser.add_argument("--dim", type=int, default=1024)
    parser.add_argument("--vectors-per-file", type=int, default=5000)
    args = parser.parse_args()

    conn = sqlite3.connect(f"file:{args.source_db}?mode=ro", uri=True)
    try:
        slice_idx_by_id = {
            row[0]: int(row[1])
            for row in conn.execute("SELECT slice_id, slice_idx FROM slices")
        }
        rows = conn.execute(
            "SELECT slice_id, vec_blob FROM embeddings WHERE model = ? AND dim = ? "
            "ORDER BY slice_id",
            (args.model, args.dim),
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        raise RuntimeError(f"No embeddings found for model={args.model} dim={args.dim}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for old in args.output_dir.glob("vectors_*.ndjson"):
        old.unlink()

    written = 0
    file_index = 0
    handle = None
    try:
        for slice_id, blob in rows:
            if written % args.vectors_per_file == 0:
                if handle:
                    handle.close()
                handle = (args.output_dir / f"vectors_{file_index:03d}.ndjson").open(
                    "w", encoding="utf-8"
                )
                file_index += 1
            values = list(struct.unpack(f"<{args.dim}f", blob[: args.dim * 4]))
            if len(values) != args.dim:
                raise RuntimeError(f"Bad vector length for {slice_id}: {len(values)}")
            handle.write(json.dumps({
                "id": str(slice_idx_by_id[slice_id]),
                "values": values,
                "metadata": {"slice_idx": slice_idx_by_id[slice_id], "slice_id": slice_id},
            }, separators=(",", ":")) + "\n")
            written += 1
    finally:
        if handle:
            handle.close()

    print(f"vectors={written} files={file_index} output_dir={args.output_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
