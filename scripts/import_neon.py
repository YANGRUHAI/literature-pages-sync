#!/usr/bin/env python3
"""Import the Middle East GraphRAG backend data into Neon Postgres.

Sources (both read-only):
  --slim-db  slim SQLite built by build_me_d1.py (papers/slices/relations/
             communities/equiv_groups/meta)
  --full-db  master me_graphrag.db; entity graph tables graph_entities /
             graph_entity_mentions / graph_relations / graph_communities
             are imported from here (mention_count>=2 subset) when present

Target: Neon Postgres via DATABASE_URL env var (direct, non-pooled endpoint
preferred for COPY). Requires: pip install "psycopg[binary]"

Vectors live in Pinecone only; Neon holds backend data (papers, slices,
relations, communities, equiv_groups) and full-text search.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

SCHEMA = """
DROP TABLE IF EXISTS embeddings, relations, slices, papers, communities, equiv_groups, meta, entities, entity_aliases, entity_mentions, entity_relations, entity_communities CASCADE;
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
CREATE TABLE entities(
  id int PRIMARY KEY, name text, type text, aliases_json text,
  mention_count int, description text);
CREATE TABLE entity_aliases(alias_norm text NOT NULL, entity_id int NOT NULL);
CREATE TABLE entity_mentions(entity_id int NOT NULL, slice_idx int NOT NULL,
  PRIMARY KEY(entity_id, slice_idx));
CREATE TABLE entity_relations(
  src_id int NOT NULL, dst_id int NOT NULL, rel text, note text,
  slice_idx int, source text);
CREATE TABLE entity_communities(
  id int PRIMARY KEY, level int, name text, summary text, doc_count int);
"""

INDEXES = """
CREATE INDEX slices_search_tsv_idx ON slices USING gin(search_tsv);
CREATE INDEX slices_p_idx_idx ON slices(p_idx);
CREATE INDEX relations_src_norm_idx ON relations(src_norm);
CREATE INDEX relations_dst_norm_idx ON relations(dst_norm);
CREATE INDEX relations_slice_idx_idx ON relations(slice_idx);
CREATE INDEX equiv_groups_term_norm_idx ON equiv_groups(term_norm);
CREATE INDEX entities_name_idx ON entities(lower(name));
CREATE INDEX entity_aliases_alias_norm_idx ON entity_aliases(alias_norm);
CREATE INDEX entity_mentions_slice_idx_idx ON entity_mentions(slice_idx);
CREATE INDEX entity_relations_src_idx ON entity_relations(src_id);
CREATE INDEX entity_relations_dst_idx ON entity_relations(dst_id);
CREATE INDEX entity_relations_slice_idx_idx ON entity_relations(slice_idx);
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
    ap.add_argument("--full-db", required=False, help="master db holding graph_* entity tables")
    ap.add_argument("--dry-run", action="store_true",
                    help="Count and size everything without connecting to Neon")
    args = ap.parse_args()

    slim = sqlite3.connect(f"file:{args.slim_db}?mode=ro", uri=True)

    slice_idx_by_id = {sid: idx for idx, sid in
                       rows(slim, "SELECT slice_idx, slice_id FROM slices")}
    print(f"slices={len(slice_idx_by_id)}")
    for table in ("papers", "relations", "communities", "equiv_groups"):
        print(table, slim.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    full = None
    if args.full_db:
        full = sqlite3.connect(f"file:{args.full_db}?mode=ro", uri=True)
        has_graph = full.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='graph_entities'"
        ).fetchone()[0]
        if has_graph:
            print("graph_entities m>=2", full.execute(
                "SELECT count(*) FROM graph_entities WHERE mention_count>=2").fetchone()[0])
            print("graph_entity_mentions m>=2", full.execute(
                "SELECT count(*) FROM graph_entity_mentions m JOIN graph_entities e "
                "ON e.id=m.entity_id WHERE e.mention_count>=2").fetchone()[0])
            print("graph_relations both m>=2", full.execute(
                "SELECT count(*) FROM graph_relations r JOIN graph_entities a ON a.id=r.src_id "
                "JOIN graph_entities b ON b.id=r.dst_id "
                "WHERE a.mention_count>=2 AND b.mention_count>=2").fetchone()[0])
            print("graph_communities named", full.execute(
                "SELECT count(*) FROM graph_communities WHERE name IS NOT NULL AND name<>''").fetchone()[0])
        else:
            print("full-db has no graph_entities; entity tables will be empty")
            full = None
    if args.dry_run:
        # Exercise the tsvector builder on a sample.
        sample = slim.execute(
            "SELECT title_zh, summary_zh, tags_json FROM slices LIMIT 1").fetchone()
        print("sample tsvector:", tsvector_literal(*sample)[:200])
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
            if full is not None:
                copy("entities", "id,name,type,aliases_json,mention_count,description",
                     rows(full, "SELECT id,name,type,aliases_json,mention_count,description "
                                "FROM graph_entities WHERE mention_count>=2"))
                def alias_rows():
                    for eid, name, aliases_json in rows(full,
                            "SELECT id,name,aliases_json FROM graph_entities WHERE mention_count>=2"):
                        seen = set()
                        terms = [name]
                        try:
                            terms += [a for a in json.loads(aliases_json or "[]") if isinstance(a, str)]
                        except Exception:
                            pass
                        for term in terms:
                            norm = str(term or "").strip().lower()
                            if len(norm) >= 2 and norm not in seen:
                                seen.add(norm)
                                yield (norm, eid)
                copy("entity_aliases", "alias_norm,entity_id", alias_rows())
                copy("entity_mentions", "entity_id,slice_idx",
                     ((eid, slice_idx_by_id[sid]) for eid, sid in rows(full,
                        "SELECT m.entity_id,m.slice_id FROM graph_entity_mentions m "
                        "JOIN graph_entities e ON e.id=m.entity_id WHERE e.mention_count>=2")
                      if sid in slice_idx_by_id))
                copy("entity_relations", "src_id,dst_id,rel,note,slice_idx,source",
                     ((a, b, rel, note, slice_idx_by_id.get(sid), src) for a, b, rel, note, sid, src in rows(full,
                        "SELECT r.src_id,r.dst_id,r.rel,r.note,r.slice_id,r.source FROM graph_relations r "
                        "JOIN graph_entities a ON a.id=r.src_id JOIN graph_entities b ON b.id=r.dst_id "
                        "WHERE a.mention_count>=2 AND b.mention_count>=2")))
                copy("entity_communities", "id,level,name,summary,doc_count",
                     rows(full, "SELECT id,level,name,summary,doc_count FROM graph_communities "
                                "WHERE name IS NOT NULL AND name<>''"))


        pg.execute(INDEXES)
        for table in ("papers", "slices", "relations", "communities",
                      "equiv_groups", "entities", "entity_aliases",
                      "entity_mentions", "entity_relations", "entity_communities"):
            n = pg.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            print(f"verify {table}: {n}")
        size = pg.execute(
            "SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0]
        print("database size:", size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
