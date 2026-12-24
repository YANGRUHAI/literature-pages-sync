#!/usr/bin/env python3
"""Import the next resumable Middle East GraphRAG chunk into Cloudflare D1."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def run_wrangler(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["wrangler", *args],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if check and result.returncode != 0:
        raise RuntimeError(f"wrangler {' '.join(args)} failed with {result.returncode}")
    return result


def query_meta(database: str) -> dict[str, str]:
    result = run_wrangler([
        "d1", "execute", database, "--remote", "--json",
        "--command", "SELECT key, value FROM meta WHERE key LIKE 'import_%';",
    ], check=False)
    if result.returncode != 0:
        return {}
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {}
    rows: list[dict] = []
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                rows.extend(item.get("results") or [])
    elif isinstance(payload, dict):
        rows = payload.get("results") or []
    return {str(row.get("key")): str(row.get("value")) for row in rows}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunk-dir", type=Path, required=True)
    parser.add_argument("--database", default=os.environ.get("ME_D1_DATABASE_NAME", "me-graphrag"))
    parser.add_argument("--max-chunks", type=int, default=1)
    parser.add_argument("--reset", action="store_true", help="Drop project tables and restart")
    args = parser.parse_args()

    manifest = json.loads((args.chunk_dir / "manifest.json").read_text(encoding="utf-8"))
    total = int(manifest["total_chunks"])
    data_hash = str(manifest["data_hash"])

    if args.reset:
        run_wrangler([
            "d1", "execute", args.database, "--remote", "--command",
            "DROP TABLE IF EXISTS slices_fts; DROP TABLE IF EXISTS relations; "
            "DROP TABLE IF EXISTS communities; DROP TABLE IF EXISTS equiv_groups; "
            "DROP TABLE IF EXISTS slices; DROP TABLE IF EXISTS papers; "
            "DROP TABLE IF EXISTS meta;",
        ])
        meta: dict[str, str] = {}
    else:
        meta = query_meta(args.database)

    existing_hash = meta.get("import_data_hash")
    if existing_hash and existing_hash != data_hash:
        raise RuntimeError(
            "D1 contains a different data_hash. Re-run with --reset only if "
            "replacing the imported GraphRAG data is intended."
        )

    next_chunk = int(meta.get("import_next_chunk", "0") or 0)
    if next_chunk >= total:
        print(f"D1 import already complete: {total}/{total} chunks")
        return 0

    imported = 0
    while next_chunk < total and imported < max(1, args.max_chunks):
        chunk = manifest["chunks"][next_chunk]
        path = args.chunk_dir / chunk["file"]
        print(
            f"Importing chunk {next_chunk + 1}/{total}: {path} "
            f"(estimated rows written={chunk['estimated_rows_written']})"
        )
        run_wrangler([
            "d1", "execute", args.database, "--remote", f"--file={path}",
        ])
        next_chunk += 1
        imported += 1
        run_wrangler([
            "d1", "execute", args.database, "--remote", "--command",
            "INSERT INTO meta(key, value) VALUES "
            f"('import_data_hash', '{data_hash}'), "
            f"('import_next_chunk', '{next_chunk}'), "
            f"('import_total_chunks', '{total}') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value;",
        ])

    print(f"D1 import progress: {next_chunk}/{total} chunks")
    return 0


if __name__ == "__main__":
    sys.exit(main())
