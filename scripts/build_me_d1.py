#!/usr/bin/env python3
"""Build a slim Cloudflare D1 database/SQL import for Middle East Studies.

The local GraphRAG SQLite database is about 939 MB, above D1 Free's 500 MB
per-database limit. This script keeps only the tables/columns the online
/api/query Worker needs, rebuilds a contentless FTS5 index from pre-tokenized
Chinese bigrams, and excludes embeddings and ingestion bookkeeping.

Two input modes are supported:
  1. --source-db me_graphrag.db
  2. --corpus-dir DIR containing corpus_data_part*.json.gz,
     middle_east_literature_tag_web.html, missing_relations.jsonl and
     communities_polished.json
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

REL_LABELS = {
    "drives": "因果驱动",
    "supports": "赋能支撑",
    "constrains": "制约冲突",
    "compares": "对照比较",
    "risks": "风险来源",
}

SCHEMA = """
DROP TABLE IF EXISTS slices_fts;
DROP TABLE IF EXISTS relations;
DROP TABLE IF EXISTS communities;
DROP TABLE IF EXISTS equiv_groups;
DROP TABLE IF EXISTS slices;
DROP TABLE IF EXISTS papers;
DROP TABLE IF EXISTS meta;
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE papers(
  p_idx INTEGER PRIMARY KEY, doc_id TEXT, title_zh TEXT, short_label TEXT,
  authors TEXT, year INTEGER, journal TEXT, doi TEXT, drive_url TEXT
) WITHOUT ROWID;
CREATE TABLE slices(
  slice_idx INTEGER PRIMARY KEY, slice_id TEXT, doc_id TEXT,
  p_idx INTEGER, page_range TEXT, title_zh TEXT, summary_zh TEXT,
  tags_json TEXT, node_id TEXT
) WITHOUT ROWID;
CREATE TABLE relations(
  slice_idx INTEGER NOT NULL, src_norm TEXT NOT NULL, dst_norm TEXT NOT NULL,
  rel_type TEXT NOT NULL, src_name TEXT, rel_label TEXT, dst_name TEXT,
  note_zh TEXT, layer TEXT, src_node_id TEXT, dst_node_id TEXT,
  doc_id TEXT, weight REAL,
  PRIMARY KEY(slice_idx, src_norm, dst_norm, rel_type)
) WITHOUT ROWID;
CREATE INDEX idx_rel_src ON relations(src_norm);
CREATE INDEX idx_rel_dst ON relations(dst_norm);
CREATE TABLE communities(
  id TEXT PRIMARY KEY, name TEXT, full_chain TEXT, depth INTEGER,
  doc_count INTEGER, slice_count INTEGER, summary_zh TEXT,
  top_entities_json TEXT, top_relations_json TEXT, url TEXT
) WITHOUT ROWID;
CREATE TABLE equiv_groups(group_id INTEGER, term_raw TEXT, term_norm TEXT);
CREATE INDEX idx_equiv_term ON equiv_groups(term_norm);
CREATE VIRTUAL TABLE slices_fts USING fts5(
  title_tokens, summary_tokens, tags_tokens,
  content='', tokenize='unicode61', columnsize=0
);
""".strip()

CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
ASCII_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")
ARABIC_RE = re.compile(r"[\u0600-\u06ff]+")


def clean_tag(tag: Any) -> str:
    if isinstance(tag, dict):
        return str(tag.get("name") or tag.get("label") or tag.get("value") or "").strip()
    value = str(tag or "").strip()
    return value.split(":", 1)[1].strip() if ":" in value else value


def clean_tags(raw: Any) -> list[str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except json.JSONDecodeError:
            raw = [raw]
    if not isinstance(raw, list):
        return []
    return [tag for tag in (clean_tag(item) for item in raw) if tag]


def tokens(text: Any) -> str:
    value = str(text or "").lower()
    result: list[str] = []
    for segment in CJK_RE.findall(value):
        if len(segment) == 1:
            result.append(segment)
        else:
            result.extend(segment[i : i + 2] for i in range(len(segment) - 1))
    result.extend(token for token in ASCII_RE.findall(value) if len(token) >= 2)
    result.extend(token for token in ARABIC_RE.findall(value) if len(token) >= 2)
    return " ".join(result)


def parse_shell(html: str) -> dict[str, Any]:
    marker = "const SHELL = "
    start = html.find(marker)
    if start < 0:
        raise ValueError("const SHELL not found in HTML")
    start = html.find("{", start + len(marker))
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(html)):
        char = html[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(html[start : index + 1])
    raise ValueError("Unterminated SHELL object in HTML")


def unpack_shell(shell: dict[str, Any]):
    names = shell["nm"]
    nodes: list[tuple] = []
    slice_to_node: dict[tuple[int, int], tuple[str, str]] = {}
    counter = 0

    def walk(arr: list[Any], parent_id: str | None, depth: int, chain: list[str]) -> None:
        nonlocal counter
        seq = counter
        counter += 1
        node_id = "root" if seq == 0 else f"n{seq}"
        name_idx = int(arr[0])
        name = str(names[name_idx])
        current_chain = chain + [name]
        full_chain = " > ".join(current_chain)
        if arr[1] == 0:
            index = 2
            while index + 1 < len(arr):
                p_idx = int(arr[index])
                raw_slices = arr[index + 1]
                slice_indexes = raw_slices if isinstance(raw_slices, list) else [raw_slices]
                for slice_idx in slice_indexes:
                    slice_to_node.setdefault(
                        (p_idx, int(slice_idx)), (node_id, full_chain)
                    )
                index += 2
        else:
            for child in arr[1]:
                walk(child, node_id, depth + 1, current_chain)
        nodes.append((node_id, seq, name_idx, name, parent_id, depth, full_chain))

    walk(shell["t"], None, 0, [])
    return nodes, slice_to_node


def relation_row(
    source: Any,
    target: Any,
    relation_type: Any,
    note: Any,
    layer: str,
    src_node_id: str,
    dst_node_id: str,
    slice_idx: int,
    doc_id: str,
    weight: float,
) -> tuple | None:
    src = str(source or "").strip()
    dst = str(target or "").strip()
    if not src or not dst:
        return None
    rel_type = str(relation_type or "supports").strip()
    if rel_type not in REL_LABELS:
        rel_type = "supports"
    return (
        int(slice_idx),
        src.lower(),
        dst.lower(),
        rel_type,
        src,
        REL_LABELS[rel_type],
        dst,
        str(note or "").strip(),
        layer,
        src_node_id or "",
        dst_node_id or "",
        doc_id or "",
        float(weight or 1.0),
    )


def load_from_corpus(corpus_dir: Path) -> dict[str, list[tuple]]:
    html_path = corpus_dir / "middle_east_literature_tag_web.html"
    shell = parse_shell(html_path.read_text(encoding="utf-8"))
    nodes, slice_to_node = unpack_shell(shell)
    name_to_node: dict[str, str] = {}
    for node in nodes:
        name_to_node.setdefault(node[3], node[0])

    missing: dict[str, list[dict[str, Any]]] = {}
    missing_path = corpus_dir / "missing_relations.jsonl"
    if missing_path.exists():
        with missing_path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                item = json.loads(line)
                missing[item["slice_id"]] = item.get("suggested_relations") or []

    papers: list[tuple] = []
    slices: list[tuple] = []
    fts: list[tuple] = []
    relations: list[tuple] = []

    node_by_seq = {node[1]: node for node in nodes}
    for src_seq, rel_type, dst_seq, note in shell.get("r") or []:
        src_node = node_by_seq.get(int(src_seq))
        dst_node = node_by_seq.get(int(dst_seq))
        if not src_node or not dst_node:
            continue
        row = relation_row(
            src_node[3], dst_node[3], rel_type, note, "macro",
            src_node[0], dst_node[0], -1, "", 5.0,
        )
        if row:
            relations.append(row)

    p_idx = 0
    slice_idx = 0
    parts = sorted(corpus_dir.glob("corpus_data_part*.json.gz"))
    if not parts:
        raise FileNotFoundError(f"No corpus_data_part*.json.gz in {corpus_dir}")
    for part in parts:
        with gzip.open(part, "rt", encoding="utf-8") as handle:
            data = json.load(handle)
        for paper in data.get("papers", []):
            papers.append((
                p_idx,
                paper.get("doc_id"),
                paper.get("title_zh"),
                paper.get("short_label"),
                paper.get("authors"),
                paper.get("year"),
                paper.get("journal"),
                paper.get("doi"),
                paper.get("drive_url"),
            ))
            for local_slice_idx, item in enumerate(paper.get("slices") or []):
                slice_id = str(item.get("id") or "")
                tags = clean_tags(item.get("tags") or [])
                node_id, chain = slice_to_node.get(
                    (p_idx, local_slice_idx), ("root", "中东研究")
                )
                slices.append((
                    slice_idx,
                    slice_id,
                    paper.get("doc_id"),
                    p_idx,
                    item.get("page_range"),
                    item.get("title_zh"),
                    item.get("summary_zh"),
                    json.dumps(tags, ensure_ascii=False),
                    node_id,
                ))
                fts.append((
                    slice_idx + 1,
                    tokens(item.get("title_zh")),
                    tokens(item.get("summary_zh")),
                    tokens(" ".join(tags) + " " + str(paper.get("title_zh") or "")),
                ))
                raw_relations = [
                    rel for rel in item.get("suggested_relations") or []
                    if isinstance(rel, dict)
                ]
                raw_relations.extend(missing.get(slice_id, []))
                for rel in raw_relations:
                    row = relation_row(
                        rel.get("source"),
                        rel.get("target"),
                        rel.get("relation_type"),
                        rel.get("note_zh"),
                        "micro",
                        name_to_node.get(str(rel.get("source") or "").strip(), ""),
                        name_to_node.get(str(rel.get("target") or "").strip(), ""),
                        slice_idx,
                        str(paper.get("doc_id") or ""),
                        1.0,
                    )
                    if row:
                        relations.append(row)
                slice_idx += 1
            p_idx += 1

    communities: list[tuple] = []
    communities_path = corpus_dir / "communities_polished.json"
    if communities_path.exists():
        for item in json.loads(communities_path.read_text(encoding="utf-8")):
            communities.append((
                item.get("id"),
                item.get("name"),
                item.get("full_chain"),
                item.get("depth"),
                item.get("doc_count"),
                item.get("slice_count"),
                item.get("summary_zh"),
                json.dumps(item.get("top_entities") or [], ensure_ascii=False),
                json.dumps(item.get("top_relations") or [], ensure_ascii=False),
                item.get("url"),
            ))

    equiv: list[tuple] = []
    for group_id, group in enumerate(shell.get("eq") or []):
        for term in group:
            equiv.append((group_id, str(term), str(term).strip().lower()))

    return {
        "papers": papers,
        "slices": slices,
        "fts": fts,
        "relations": relations,
        "communities": communities,
        "equiv_groups": equiv,
    }


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def load_from_source_db(source_db: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        papers = [tuple(row) for row in conn.execute(
            "SELECT p_idx, doc_id, title_zh, short_label, authors, year, journal, doi, drive_url "
            "FROM papers ORDER BY p_idx"
        )]
        paper_titles = {row[0]: row[2] or "" for row in papers}

        slice_columns = table_columns(conn, "slices")
        slice_idx_expr = "slice_idx" if "slice_idx" in slice_columns else "rowid - 1"
        node_expr = "primary_node_id" if "primary_node_id" in slice_columns else "node_id"
        slices: list[tuple] = []
        fts: list[tuple] = []
        for row in conn.execute(
            f"SELECT {slice_idx_expr} AS out_slice_idx, slice_id, doc_id, p_idx, "
            f"page_range, title_zh, summary_zh, tags_json, {node_expr} AS node_id "
            "FROM slices ORDER BY out_slice_idx"
        ):
            tags = clean_tags(row["tags_json"])
            slices.append((
                row["out_slice_idx"], row["slice_id"], row["doc_id"], row["p_idx"],
                row["page_range"], row["title_zh"], row["summary_zh"],
                json.dumps(tags, ensure_ascii=False), row["node_id"],
            ))
            fts.append((
                int(row["out_slice_idx"]) + 1,
                tokens(row["title_zh"]),
                tokens(row["summary_zh"]),
                tokens(" ".join(tags) + " " + paper_titles.get(row["p_idx"], "")),
            ))

        slice_idx_by_id = {row[1]: row[0] for row in slices}
        relations: list[tuple] = []
        for row in conn.execute(
            "SELECT src_name, rel_type, dst_name, note_zh, layer, src_node_id, "
            "dst_node_id, slice_id, doc_id, weight FROM relations"
        ):
            item = relation_row(
                row["src_name"], row["dst_name"], row["rel_type"], row["note_zh"],
                row["layer"] or "micro", row["src_node_id"] or "",
                row["dst_node_id"] or "",
                slice_idx_by_id.get(row["slice_id"], -1),
                row["doc_id"] or "", row["weight"] or 1.0,
            )
            if item:
                relations.append(item)

        communities: list[tuple] = []
        community_columns = table_columns(conn, "communities")
        id_expr = "community_id" if "community_id" in community_columns else "id"
        for row in conn.execute(
            f"SELECT {id_expr} AS id, name, full_chain, depth, doc_count, slice_count, "
            "summary_zh, top_entities_json, top_relations_json FROM communities"
        ):
            communities.append((
                row["id"], row["name"], row["full_chain"], row["depth"],
                row["doc_count"], row["slice_count"], row["summary_zh"],
                row["top_entities_json"] or "[]", row["top_relations_json"] or "[]",
                f"https://literature-on-middle-east-studies.pages.dev/#tag-{row['id']}",
            ))

        equiv = [tuple(row) for row in conn.execute(
            "SELECT group_id, term_raw, term_norm FROM equiv_groups"
        )] if "equiv_groups" in {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")
        } else []

        return {
            "papers": papers,
            "slices": slices,
            "fts": fts,
            "relations": relations,
            "communities": communities,
            "equiv_groups": equiv,
        }
    finally:
        conn.close()


def write_sqlite(data: dict[str, list[tuple]], output_db: Path) -> None:
    output_db.parent.mkdir(parents=True, exist_ok=True)
    output_db.unlink(missing_ok=True)
    conn = sqlite3.connect(output_db)
    try:
        conn.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;\n" + SCHEMA)
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("schema_version", "2"),
                ("papers", str(len(data["papers"]))),
                ("slices", str(len(data["slices"]))),
                ("relations", str(len(data["relations"]))),
                ("communities", str(len(data["communities"]))),
            ],
        )
        conn.executemany("INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?)", data["papers"])
        conn.executemany("INSERT INTO slices VALUES (?,?,?,?,?,?,?,?,?)", data["slices"])
        conn.executemany(
            "INSERT INTO slices_fts(rowid, title_tokens, summary_tokens, tags_tokens) VALUES (?,?,?,?)",
            data["fts"],
        )
        conn.executemany(
            "INSERT INTO relations(slice_idx,src_norm,dst_norm,rel_type,src_name,"
            "rel_label,dst_name,note_zh,layer,src_node_id,dst_node_id,doc_id,weight) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            data["relations"],
        )
        conn.executemany(
            "INSERT INTO communities VALUES (?,?,?,?,?,?,?,?,?,?)", data["communities"]
        )
        conn.executemany("INSERT INTO equiv_groups VALUES (?,?,?)", data["equiv_groups"])
        conn.commit()
        conn.execute("VACUUM")
        conn.commit()
    finally:
        conn.close()


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def write_insert_batches(
    handle,
    table: str,
    columns: str,
    rows: Iterable[tuple],
    max_statement_bytes: int = 90_000,
) -> None:
    prefix = f"INSERT INTO {table}({columns}) VALUES "
    batch: list[str] = []
    batch_bytes = len(prefix.encode("utf-8"))

    def flush() -> None:
        nonlocal batch, batch_bytes
        if batch:
            handle.write(prefix + ",\n".join(batch) + ";\n")
            batch = []
            batch_bytes = len(prefix.encode("utf-8"))

    for row in rows:
        encoded = "(" + ",".join(sql_literal(value) for value in row) + ")"
        encoded_bytes = len(encoded.encode("utf-8")) + 2
        if batch and batch_bytes + encoded_bytes > max_statement_bytes:
            flush()
        batch.append(encoded)
        batch_bytes += encoded_bytes
    flush()


def write_sql(data: dict[str, list[tuple]], output_sql: Path) -> None:
    output_sql.parent.mkdir(parents=True, exist_ok=True)
    with output_sql.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("-- Middle East Studies GraphRAG D1 import. Re-running replaces these tables.\n")
        handle.write("PRAGMA foreign_keys=OFF;\n")
        handle.write(SCHEMA + "\n")
        write_insert_batches(handle, "meta", "key,value", [
            ("schema_version", "2"),
            ("papers", str(len(data["papers"]))),
            ("slices", str(len(data["slices"]))),
            ("relations", str(len(data["relations"]))),
            ("communities", str(len(data["communities"]))),
        ])
        write_insert_batches(
            handle, "papers",
            "p_idx,doc_id,title_zh,short_label,authors,year,journal,doi,drive_url",
            data["papers"],
        )
        write_insert_batches(
            handle, "slices",
            "slice_idx,slice_id,doc_id,p_idx,page_range,title_zh,summary_zh,tags_json,node_id",
            data["slices"],
        )
        write_insert_batches(
            handle, "slices_fts", "rowid,title_tokens,summary_tokens,tags_tokens", data["fts"]
        )
        write_insert_batches(
            handle, "relations",
            "slice_idx,src_norm,dst_norm,rel_type,src_name,rel_label,dst_name,"
            "note_zh,layer,src_node_id,dst_node_id,doc_id,weight",
            data["relations"],
        )
        write_insert_batches(
            handle, "communities",
            "id,name,full_chain,depth,doc_count,slice_count,summary_zh,"
            "top_entities_json,top_relations_json,url",
            data["communities"],
        )
        write_insert_batches(
            handle, "equiv_groups", "group_id,term_raw,term_norm", data["equiv_groups"]
        )


def dedupe_relations(rows: list[tuple]) -> list[tuple]:
    """Collapse duplicate directed edges on the relations primary key."""
    best: dict[tuple, tuple] = {}
    for row in rows:
        key = row[:4]
        existing = best.get(key)
        if existing is None or (len(str(row[7] or "")), float(row[12] or 0)) > (
            len(str(existing[7] or "")), float(existing[12] or 0)
        ):
            best[key] = row
    return sorted(best.values(), key=lambda row: (row[0], row[1], row[2], row[3]))


def write_chunks(
    data: dict[str, list[tuple]], chunk_dir: Path, write_budget: int
) -> dict[str, Any]:
    """Write resumable SQL chunks sized for D1 Free's daily row-write limit.

    Estimated write factors include secondary indexes. FTS5 shadow-table
    writes are estimated at 0.8 per slice; relations at 3 per row (table +
    src/dst indexes; slice lookup uses the clustered primary-key prefix).
    """
    chunk_dir.mkdir(parents=True, exist_ok=True)
    for old in chunk_dir.glob("chunk_*.sql"):
        old.unlink()

    digest = hashlib.sha256()
    for key in sorted(data):
        digest.update(key.encode("utf-8"))
        for row in data[key]:
            digest.update(repr(row).encode("utf-8"))
    data_hash = digest.hexdigest()

    # Ordered work items: (table, columns, rows, estimated writes per row)
    work: list[tuple[str, str, list[tuple], float]] = [
        ("papers", "p_idx,doc_id,title_zh,short_label,authors,year,journal,doi,drive_url", data["papers"], 1.0),
        ("communities", "id,name,full_chain,depth,doc_count,slice_count,summary_zh,top_entities_json,top_relations_json,url", data["communities"], 1.0),
        ("equiv_groups", "group_id,term_raw,term_norm", data["equiv_groups"], 2.0),
        ("slices", "slice_idx,slice_id,doc_id,p_idx,page_range,title_zh,summary_zh,tags_json,node_id", data["slices"], 1.0),
        ("slices_fts", "rowid,title_tokens,summary_tokens,tags_tokens", data["fts"], 0.8),
        ("relations", "slice_idx,src_norm,dst_norm,rel_type,src_name,rel_label,dst_name,note_zh,layer,src_node_id,dst_node_id,doc_id,weight", data["relations"], 3.0),
    ]

    chunks: list[dict[str, Any]] = []
    chunk_index = 0
    handle = None
    estimated = 0.0
    row_count = 0

    def open_chunk() -> None:
        nonlocal handle, estimated, row_count
        path = chunk_dir / f"chunk_{chunk_index:03d}.sql"
        handle = path.open("w", encoding="utf-8", newline="\n")
        handle.write(f"-- Middle East GraphRAG D1 chunk {chunk_index}; data_hash={data_hash}\n")
        handle.write("PRAGMA foreign_keys=OFF;\n")
        if chunk_index == 0:
            handle.write(SCHEMA + "\n")
            write_insert_batches(handle, "meta", "key,value", [
                ("schema_version", "2"),
                ("papers", str(len(data["papers"]))),
                ("slices", str(len(data["slices"]))),
                ("relations", str(len(data["relations"]))),
                ("communities", str(len(data["communities"]))),
                ("import_data_hash", data_hash),
            ])
            estimated = 20.0
        else:
            estimated = 0.0
        row_count = 0

    def close_chunk() -> None:
        nonlocal handle, chunk_index
        if handle is None:
            return
        handle.close()
        path = chunk_dir / f"chunk_{chunk_index:03d}.sql"
        chunks.append({
            "index": chunk_index,
            "file": path.name,
            "rows": row_count,
            "estimated_rows_written": int(estimated + 0.999),
            "bytes": path.stat().st_size,
        })
        chunk_index += 1
        handle = None

    open_chunk()
    for table, columns, rows, factor in work:
        offset = 0
        while offset < len(rows):
            remaining_budget = write_budget - estimated
            if remaining_budget < factor:
                close_chunk()
                open_chunk()
                remaining_budget = write_budget - estimated
            take = min(len(rows) - offset, int(remaining_budget / factor))
            if take <= 0:
                close_chunk()
                open_chunk()
                continue
            batch = rows[offset : offset + take]
            write_insert_batches(handle, table, columns, batch)
            estimated += len(batch) * factor
            row_count += len(batch)
            offset += take
    close_chunk()

    manifest = {
        "data_hash": data_hash,
        "write_budget": write_budget,
        "total_chunks": len(chunks),
        "counts": {key: len(value) for key, value in data.items()},
        "chunks": chunks,
    }
    (chunk_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--source-db", type=Path, help="Local me_graphrag.db")
    source.add_argument("--corpus-dir", type=Path, help="Directory with corpus/HTML/relation files")
    parser.add_argument("--output-db", type=Path, help="Write slim SQLite database")
    parser.add_argument("--output-sql", type=Path, help="Write one-shot D1 import SQL (Workers Paid)")
    parser.add_argument("--chunk-dir", type=Path, help="Write resumable daily D1 import chunks")
    parser.add_argument(
        "--chunk-write-budget", type=int, default=90_000,
        help="Estimated D1 rows written per chunk (default: 90000)",
    )
    args = parser.parse_args()

    if not args.output_db and not args.output_sql and not args.chunk_dir:
        parser.error("At least one output option is required")

    data = (
        load_from_source_db(args.source_db)
        if args.source_db
        else load_from_corpus(args.corpus_dir)
    )
    # SQLite text can contain NUL bytes from upstream extraction; D1 SQL
    # imports reject them, and they have no display value in the API.
    data["relations"] = dedupe_relations(data["relations"])
    data = {
        key: [
            tuple(value.replace("\x00", "") if isinstance(value, str) else value for value in row)
            for row in rows
        ]
        for key, rows in data.items()
    }
    print(
        f"papers={len(data['papers'])} slices={len(data['slices'])} "
        f"relations={len(data['relations'])} communities={len(data['communities'])} "
        f"equiv_terms={len(data['equiv_groups'])}"
    )
    if args.output_db:
        write_sqlite(data, args.output_db)
        print(f"output_db={args.output_db} bytes={args.output_db.stat().st_size}")
    if args.output_sql:
        write_sql(data, args.output_sql)
        print(f"output_sql={args.output_sql} bytes={args.output_sql.stat().st_size}")
    if args.chunk_dir:
        manifest = write_chunks(data, args.chunk_dir, args.chunk_write_budget)
        print(
            f"chunk_dir={args.chunk_dir} chunks={manifest['total_chunks']} "
            f"data_hash={manifest['data_hash']}"
        )
        for chunk in manifest["chunks"]:
            print(
                f"  {chunk['file']} rows={chunk['rows']} "
                f"estimated_rows_written={chunk['estimated_rows_written']} "
                f"bytes={chunk['bytes']}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
