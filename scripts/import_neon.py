#!/usr/bin/env python3
"""Import the Middle East GraphRAG backend + embeddings into Neon Postgres.

Sources (both read-only):
  --slim-db  slim SQLite built by build_me_d1.py (papers/slices/relations/
             communities/equiv_groups/meta)
  --full-db  full me_graphrag.db (embeddings table, bge-m3 1024-dim float32)

Target: Neon Postgres via DATABASE_URL env var (direct, non-pooled endpoint
preferred for COPY). Requires: pip install "psycopg[binary]"

Vector search is exact (no ANN index): 79,562 x 1024 float32 = ~326 MB,
seq-scan dot products are fast enough at showroom traffic and keep the
database well under the 1 GB free-tier limit.
"""
import argparse
import json
import os
import re
import sqlite3
import struct
import sys
from pathlib import Path

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
DROP TABLE IF EXISTS embeddings, relations, slices, papers, communities, equiv_groups, meta CASCADE;
CREATE TABLE meta(key text PRIMARY KEY, value text);
CREATE TABLE papers(
  p_idx int PRIMARY KEY, doc_id text, title_zh text, short_label text,
  authors text, year int, journal text, doi text, drive_url text);
CREATE TABLE slices(
  slice_idx int PRIMARY KEY, slice_id text, doc_id text, p_idx int,
  page_range text, title_zh text, summary_zh text, tags_json text,
  node_id text, search_tsv tsvector);
CREATE TABLE relations(
  slice_idx int NOT NULL, src_norm text NOT NULL, dst_norm text NOT NULL,
  rel_type text NOT NULL, src_name text, rel_label text, dst_name text,
  note_zh text, layer text, src_node_id text, dst_node_id text,
  doc_id text, weight real,
  PRIMARY KEY(slice_idx, src_norm, dst_norm, rel_type));
CREATE TABLE communities(
  id text PRIMARY KEY, name text, full_chain text, depth int,
  doc_count int, slice_count int, summary_zh text,
  top_entities_json text, top_relations_json text, url text);
CREATE TABLE equiv_groups(group_id int, term_raw text, term_norm text);
CREATE TABLE embeddings(slice_idx int PRIMARY KEY, vec vector(1024) NOT NULL);
"""

INDEXES = """
CREATE INDEX slices_search_tsv_idx ON slices USING gin(search_tsv);
CREATE INDEX slices_p_idx_idx ON slices(p_idx);
CREATE INDEX relations_src_norm_idx ON relations(src_norm);
CREATE INDEX relations_dst_norm_idx ON relations(dst_norm);
CREATE INDEX relations_slice_idx_idx ON relations(slice_idx);
CREATE INDEX equiv_groups_term_norm_idx ON equiv_groups(term_norm);
ANALYZE;
"""

CJK = re.compile(r"[一-鿿]+")
LATIN = re.compile(r"[a-z0-9][a-z0-9_.-]*")
ARABIC = re.compile(r"[؀-ۿ]+")


def tokens(text):
    value = str(text or "").lower()
    out = []
    for seg in CJK.findall(value):
        if len(seg) == 1:
            out.append(seg)
        else:
            out.extend(seg[i:i + 2] for i in range(len(seg) - 1))
    out.extend(t for t in LATIN.findall(value) if len(t) >= 2)
    out.extend(t for t in ARABIC.findall(value) if len(t) >= 2)
    return out


def tsvector_literal(title, summary, tags_json):
    """Weighted tsvector literal: title=A, tags=B, summary=C (mirrors the
    old FTS5 bm25 column weights 5/4/1 closely enough for ts_rank)."""
    try:
        tags = json.loads(tags_json or "[]")
        tag_text = " ".join(
            str(t.get("name") or t.get("label") or "") if isinstance(t, dict) else str(t)
            for t in tags)
    except Exception:
        tag_text = ""
    best = {}
    for text, weight in ((title, "A"), (tag_text, "B"), (summary, "C")):
        for tok in set(tokens(text)):
            if tok not in best:  # A seen first, then B, then C: keep highest
                best[tok] = weight
    return " ".join(
        f"'{tok.replace(chr(39), chr(39) * 2)}':1{weight}"
        for tok, weight in best.items())


def rows(conn, query):
    return conn.execute(query)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slim-db", required=True)
    ap.add_argument("--full-db", required=True)
    ap.add_argument("--dry-run", action="store_true",
                    help="Count and size everything without connecting to Neon")
    args = ap.parse_args()

    slim = sqlite3.connect(f"file:{args.slim_db}?mode=ro", uri=True)
    full = sqlite3.connect(f"file:{args.full_db}?mode=ro", uri=True)

    slice_idx_by_id = {sid: idx for idx, sid in
                       rows(slim, "SELECT slice_idx, slice_id FROM slices")}
    emb_count = full.execute("SELECT count(*) FROM embeddings").fetchone()[0]
    print(f"slices={len(slice_idx_by_id)} embeddings={emb_count}")
    for table in ("papers", "relations", "communities", "equiv_groups"):
        print(table, slim.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    if args.dry_run:
        # Exercise the tsvector builder on a sample.
        sample = slim.execute(
            "SELECT title_zh, summary_zh, tags_json FROM slices LIMIT 1").fetchone()
        print("sample tsvector:", tsvector_literal(*sample)[:200])
        blob = full.execute("SELECT vec_blob FROM embeddings LIMIT 1").fetchone()[0]
        vec = struct.unpack("<1024f", blob)
        print("sample vec[:3]:", vec[:3], "dim ok:", len(blob) == 4096)
        return 0

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        sys.exit("DATABASE_URL env var is required (Neon direct connection string)")
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as pg:
        pg.execute(SCHEMA)
        with pg.cursor() as cur:
            def copy(table, cols, data):
                with cur.copy(f"COPY {table} ({cols}) FROM STDIN") as cp:
                    n = 0
                    for row in data:
                        cp.write_row(row)
                        n += 1
                print(f"{table}: {n} rows")

            copy("meta", "key,value", rows(slim, "SELECT key,value FROM meta"))
            copy("papers", "p_idx,doc_id,title_zh,short_label,authors,year,journal,doi,drive_url",
                 rows(slim, "SELECT p_idx,doc_id,title_zh,short_label,authors,year,"
                            "journal,doi,drive_url FROM papers"))
            copy("slices",
                 "slice_idx,slice_id,doc_id,p_idx,page_range,title_zh,summary_zh,"
                 "tags_json,node_id,search_tsv",
                 ((r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8],
                   tsvector_literal(r[5], r[6], r[7]))
                  for r in rows(slim, "SELECT slice_idx,slice_id,doc_id,p_idx,page_range,"
                                      "title_zh,summary_zh,tags_json,node_id FROM slices")))
            copy("relations",
                 "slice_idx,src_norm,dst_norm,rel_type,src_name,rel_label,dst_name,"
                 "note_zh,layer,src_node_id,dst_node_id,doc_id,weight",
                 rows(slim, "SELECT slice_idx,src_norm,dst_norm,rel_type,src_name,rel_label,"
                            "dst_name,note_zh,layer,src_node_id,dst_node_id,doc_id,weight "
                            "FROM relations"))
            copy("communities",
                 "id,name,full_chain,depth,doc_count,slice_count,summary_zh,"
                 "top_entities_json,top_relations_json,url",
                 rows(slim, "SELECT id,name,full_chain,depth,doc_count,slice_count,summary_zh,"
                            "top_entities_json,top_relations_json,url FROM communities"))
            copy("equiv_groups", "group_id,term_raw,term_norm",
                 rows(slim, "SELECT group_id,term_raw,term_norm FROM equiv_groups"))

            def emb_rows():
                for slice_id, blob in rows(full, "SELECT slice_id, vec_blob FROM embeddings"):
                    idx = slice_idx_by_id.get(slice_id)
                    if idx is None:
                        continue
                    vec = struct.unpack("<1024f", blob)
                    yield idx, "[" + ",".join(f"{v:.7g}" for v in vec) + "]"
            copy("embeddings", "slice_idx,vec", emb_rows())

        pg.execute(INDEXES)
        for table in ("papers", "slices", "relations", "communities",
                      "equiv_groups", "embeddings"):
            n = pg.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            print(f"verify {table}: {n}")
        size = pg.execute(
            "SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0]
        print("database size:", size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
