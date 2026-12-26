#!/usr/bin/env python3
"""Import bge-m3 embeddings into Pinecone (serverless, us-east-1).

Reads embeddings from the full me_graphrag.db and slice_idx mapping from
the slim backend DB. Creates index `me-slices` (1024-dim, cosine) if it
does not exist. Requires PINECONE_API_KEY env var.

Entity-description vectors (graph_entity_embeddings in the master db,
precomputed locally with bge-m3, same model/dimension/normalization as
slice vectors) are upserted into the "entities" namespace of the same
index for semantic entity-seed matching.
"""
import argparse
import json
import os
import sqlite3
import struct
import sys
import time
import urllib.request

API = "https://api.pinecone.io"
INDEX = "me-slices"


def call(method, url, key, payload=None):
    req = urllib.request.Request(
        url, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Api-Key": key, "Content-Type": "application/json",
                 "X-Pinecone-API-Version": "2025-04"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = resp.read()
        return json.loads(body) if body else {}


def ensure_index(key):
    try:
        info = call("GET", f"{API}/indexes/{INDEX}", key)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        info = call("POST", f"{API}/indexes", key, {
            "name": INDEX, "dimension": 1024, "metric": "cosine",
            "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}}})
    for _ in range(60):
        if info.get("status", {}).get("ready"):
            return info["host"]
        time.sleep(5)
        info = call("GET", f"{API}/indexes/{INDEX}", key)
    raise RuntimeError("Pinecone index did not become ready")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slim-db", required=True)
    ap.add_argument("--full-db", required=True)
    args = ap.parse_args()
    key = os.environ.get("PINECONE_API_KEY")
    if not key:
        sys.exit("PINECONE_API_KEY env var is required")

    slim = sqlite3.connect(f"file:{args.slim_db}?mode=ro", uri=True)
    full = sqlite3.connect(f"file:{args.full_db}?mode=ro", uri=True)
    idx_by_id = {sid: idx for idx, sid in
                 slim.execute("SELECT slice_idx, slice_id FROM slices")}

    host = ensure_index(key)
    print("index host:", host)
    batch, total = [], 0
    for slice_id, blob in full.execute("SELECT slice_id, vec_blob FROM embeddings"):
        idx = idx_by_id.get(slice_id)
        if idx is None:
            continue
        batch.append({"id": str(idx),
                      "values": list(struct.unpack("<1024f", blob)),
                      "metadata": {"slice_idx": idx}})
        if len(batch) >= 200:
            call("POST", f"https://{host}/vectors/upsert", key, {"vectors": batch})
            total += len(batch)
            batch = []
            if total % 10000 == 0:
                print("upserted", total)
    if batch:
        call("POST", f"https://{host}/vectors/upsert", key, {"vectors": batch})
        total += len(batch)
    print("upserted total:", total)
    # Entity-description vectors -> "entities" namespace (same index).
    has_ent = full.execute(
        "SELECT count(*) FROM sqlite_master WHERE type='table' "
        "AND name='graph_entity_embeddings'").fetchone()[0]
    if has_ent:
        batch, ent_total = [], 0
        for entity_id, blob in full.execute(
                "SELECT entity_id, vec_blob FROM graph_entity_embeddings"):
            batch.append({"id": f"ent_{entity_id}",
                          "values": list(struct.unpack("<1024f", blob)),
                          "metadata": {"entity_id": entity_id}})
            if len(batch) >= 200:
                call("POST", f"https://{host}/vectors/upsert", key,
                     {"vectors": batch, "namespace": "entities"})
                ent_total += len(batch)
                batch = []
        if batch:
            call("POST", f"https://{host}/vectors/upsert", key,
                 {"vectors": batch, "namespace": "entities"})
            ent_total += len(batch)
        print("entity vectors upserted:", ent_total)
    else:
        print("no graph_entity_embeddings table; entities namespace skipped")
    stats = call("POST", f"https://{host}/describe_index_stats", key, {})
    print("index stats:", json.dumps(stats))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
