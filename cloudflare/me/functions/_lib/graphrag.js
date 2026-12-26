// Middle East Studies GraphRAG API for a same-site Cloudflare Pages Function.
// Backend data (papers/slices/equiv_groups/entity graph tables)
// lives in Neon Postgres; queries go through Neon's SQL-over-HTTP endpoint
// using the DATABASE_URL Pages Secret. Vector recall is an exact pgvector
// cosine scan (no ANN index); the question embedding comes from Workers AI.
// Frontend contract: GET /api/query?q=...&llm=1 -> { answer, slices, ... }
// Legacy template contract: POST /api/query { query, llm } -> same JSON shape.

const SITE_BASE_URL = "https://literature-on-middle-east-studies.pages.dev/";
const DEFAULT_WORKERS_AI_MODEL = "@cf/meta/llama-3.1-8b-instruct-fp8-fast";
const DEFAULT_EMBEDDING_MODEL = "@cf/baai/bge-m3";
const DEFAULT_LLM_BASE_URL = "https://inference-api.nousresearch.com/v1";
const DEFAULT_LLM_MODEL = "upstage/solar-mini-4-5:free";
const STOP_BIGRAMS = new Set([
  "什么", "怎么", "如何", "哪些", "哪个", "可以", "是不是", "有没有", "是否", "为什么",
  "关于", "影响", "关系", "主要", "问题", "方面", "研究", "文献", "这批", "目前",
  "一个", "一些", "他们", "我们", "进行", "通过", "以及", "之间", "存在", "具有",
  "出现", "不会", "带来", "导致", "作用", "体现", "对比", "比较", "总结", "综述", "趋势",
]);
const COLLOQUIAL_BRIDGES = {
  "政变": ["政权更迭", "政治动荡", "政权存续", "政局稳定", "社会动荡"],
  "缺水": ["水资源短缺", "水安全", "水资源治理", "跨界水", "水政治"],
  "水不够": ["水资源短缺", "水安全", "淡水危机", "干旱", "水政治"],
  "打仗": ["武装冲突", "战争", "军事干预", "安全困境", "地缘冲突"],
  "石油卖不动": ["能源转型", "去碳化", "经济多元化", "后石油", "食利国家"],
  "找工作": ["青年失业", "劳动力市场", "就业", "人力资本"],
  "没工作": ["青年失业", "就业", "社会不满"],
  "赚钱": ["经济多元化", "非油经济", "财政收入", "主权财富基金"],
  "AI": ["人工智能", "大模型", "数字主权", "科技转型"],
  "人工智能": ["AI", "大模型", "数字化转型"],
  "环保": ["气候变化", "绿色转型", "可再生能源", "碳中和"],
  "难民": ["流离失所", "移民治理", "人道主义危机"],
  "制裁": ["经济制裁", "极限施压", "金融封锁", "油气出口"],
};
const MACRO_HINTS = ["主要", "分歧", "争论", "趋势", "整体", "全局", "宏观", "综述", "几类", "哪些主题", "概括", "总结", "核心矛盾", "总体"];

function jsonResponse(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": status === 200 ? "public, max-age=300" : "no-store",
      "Access-Control-Allow-Origin": "*",
      "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type",
      "X-Content-Type-Options": "nosniff",
      ...extraHeaders,
    },
  });
}

// Neon SQL-over-HTTP endpoint: replace the first host label of the
// connection string (ep-<endpoint>[-pooler]) with "api", e.g.
// ep-foo.ap-southeast-1.aws.neon.tech -> api.ap-southeast-1.aws.neon.tech.
function neonSqlEndpoint(databaseUrl) {
  const labels = new URL(databaseUrl).hostname.split(".");
  labels[0] = "api";
  return `https://${labels.join(".")}/sql`;
}

async function neonQuery(env, sql, params = []) {
  const response = await fetch(neonSqlEndpoint(env.DATABASE_URL), {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Neon-Connection-String": env.DATABASE_URL,
    },
    body: JSON.stringify({ query: sql, params }),
  });
  if (!response.ok) throw new Error(`Neon query failed: ${response.status}`);
  const payload = await response.json();
  return payload.rows || [];
}

// Serialize a JS array as a Postgres array literal for ANY($n::text[])
// parameters; the SQL-over-HTTP API passes params as text.
function pgTextArray(values) {
  const escaped = values.map(
    (value) => `"${String(value).replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`,
  );
  return `{${escaped.join(",")}}`;
}

function pgIntArray(values) {
  return `{${values.map((value) => Math.trunc(Number(value))).join(",")}}`;
}

function unique(values) {
  return [...new Set(values.filter(Boolean))];
}

export function extractQueryTerms(query) {
  const q = String(query || "").trim().toLowerCase();
  const terms = [];
  for (const [key, expansions] of Object.entries(COLLOQUIAL_BRIDGES)) {
    if (q.includes(key.toLowerCase())) terms.push(...expansions);
  }
  for (const segment of q.match(/[\u4e00-\u9fff]+/g) || []) {
    const cleaned = segment.replace(
      /(是不是|有没有|能不能|会不会|为什么|怎么样|怎么|如何|哪些|哪个|什么|的是|以及|之间|对|与|和|在|的|了|吗|呢|啊|吧|跟|给)/g,
      " ",
    );
    for (const chunk of cleaned.split(/\s+/)) {
      if (chunk.length < 2) continue;
      if (chunk.length <= 6) terms.push(chunk);
      for (let i = 0; i < chunk.length - 1; i += 1) {
        const bigram = chunk.slice(i, i + 2);
        if (!STOP_BIGRAMS.has(bigram)) terms.push(bigram);
      }
    }
  }
  for (const token of q.match(/[a-z0-9][a-z0-9_.-]*/g) || []) {
    if (token.length >= 2) terms.push(token);
  }
  for (const token of q.match(/[\u0600-\u06ff]+/g) || []) {
    if (token.length >= 2) terms.push(token);
  }
  return unique(terms).slice(0, 40);
}

function tokenizeForFts(text) {
  const value = String(text || "").toLowerCase();
  const tokens = [];
  for (const segment of value.match(/[\u4e00-\u9fff]+/g) || []) {
    if (segment.length === 1) tokens.push(segment);
    else {
      for (let i = 0; i < segment.length - 1; i += 1) tokens.push(segment.slice(i, i + 2));
    }
  }
  for (const token of value.match(/[a-z0-9][a-z0-9_.-]*/g) || []) {
    if (token.length >= 2) tokens.push(token);
  }
  for (const token of value.match(/[\u0600-\u06ff]+/g) || []) {
    if (token.length >= 2) tokens.push(token);
  }
  return unique(tokens);
}

async function expandTerms(env, terms) {
  const candidates = unique(terms.flatMap((term) => [term, ...tokenizeForFts(term)]))
    .filter((term) => term.length >= 2)
    .slice(0, 32);
  if (!candidates.length) return { expandedTerms: terms, matchedEntities: [] };
  try {
    const groups = await neonQuery(
      env,
      "SELECT DISTINCT group_id FROM equiv_groups WHERE term_norm = ANY($1::text[]) LIMIT 6",
      [pgTextArray(candidates.map((term) => term.toLowerCase()))],
    );
    const groupIds = groups.map((row) => row.group_id);
    if (!groupIds.length) return { expandedTerms: terms, matchedEntities: [] };
    const aliases = await neonQuery(
      env,
      "SELECT term_raw FROM equiv_groups WHERE group_id = ANY($1::int[]) LIMIT 40",
      [pgIntArray(groupIds)],
    );
    const expanded = [...terms];
    const matched = [];
    for (const row of aliases) {
      const raw = String(row.term_raw || "").trim();
      if (raw) matched.push(raw);
      expanded.push(...tokenizeForFts(raw).filter((term) => term.length <= 8));
    }
    return {
      expandedTerms: unique(expanded).slice(0, 48),
      matchedEntities: unique(matched).slice(0, 10),
    };
  } catch {
    return { expandedTerms: terms, matchedEntities: [] };
  }
}

function parseTags(raw) {
  try {
    const parsed = JSON.parse(raw || "[]");
    if (!Array.isArray(parsed)) return [];
    return parsed.map((tag) => {
      if (tag && typeof tag === "object") return String(tag.name || tag.label || tag.value || "").trim();
      const value = String(tag || "").trim();
      return value.includes(":") ? value.split(":").slice(1).join(":").trim() : value;
    }).filter(Boolean);
  } catch {
    return [];
  }
}

async function ftsSearch(env, terms, candidateLimit) {
  const ftsTerms = unique(terms.flatMap((term) => tokenizeForFts(term)))
    .filter((term) => term.length >= 2 && !STOP_BIGRAMS.has(term))
    .slice(0, 32);
  if (!ftsTerms.length) return [];
  // search_tsv holds Chinese-bigram/Latin lexemes weighted title=A, tags=B,
  // summary=C; quote each token as a tsquery lexeme and OR them together.
  const tsquery = ftsTerms
    .map((term) => `'${term.replace(/\\/g, "\\\\").replace(/'/g, "''")}'`)
    .join(" | ");
  // ts_rank_cd is roughly 0..1 where FTS5 bm25 was ~0..15 (negated, lower =
  // better); scale by 10 and negate so downstream scoring keeps its meaning.
  return neonQuery(env, `
    SELECT
      s.slice_idx, s.slice_id, s.doc_id, s.p_idx, s.page_range, s.title_zh,
      s.summary_zh, s.tags_json, s.node_id,
      p.short_label, p.title_zh AS paper_title_zh, p.authors, p.year,
      p.journal, p.doi, p.drive_url,
      -10 * ts_rank_cd(s.search_tsv, to_tsquery('simple', $1)) AS bm25_score
    FROM slices s
    JOIN papers p ON p.p_idx = s.p_idx
    WHERE s.search_tsv @@ to_tsquery('simple', $1)
    ORDER BY bm25_score
    LIMIT $2
  `, [tsquery, candidateLimit]);
}


async function embedQuery(env, query) {
  if (!env?.AI || typeof env.AI.run !== "function") return null;
  const embedding = await env.AI.run(env.EMBEDDING_MODEL || DEFAULT_EMBEDDING_MODEL, {
    text: [query],
  });
  const vector = embedding?.data?.[0] || embedding?.result?.data?.[0];
  return Array.isArray(vector) && vector.length ? vector : null;
}

async function pineconeQuery(env, vector, topK, namespace) {
  const response = await fetch(`https://${env.PINECONE_INDEX_HOST}/query`, {
    method: "POST",
    headers: {
      "Api-Key": env.PINECONE_API_KEY,
      "Content-Type": "application/json",
      "X-Pinecone-API-Version": "2025-04",
    },
    body: JSON.stringify({
      vector,
      topK,
      includeMetadata: true,
      ...(namespace ? { namespace } : {}),
    }),
  });
  if (!response.ok) throw new Error(`Pinecone query failed: ${response.status}`);
  const payload = await response.json();
  return payload.matches || [];
}

async function vectorSearch(env, query, candidateLimit) {
  const vector = await embedQuery(env, query);
  if (!vector) return [];
  // Primary: Pinecone serverless index (dedicated vector store).
  if (env.PINECONE_API_KEY && env.PINECONE_INDEX_HOST) {
    const matches = await pineconeQuery(env, vector, Math.min(candidateLimit, 50));
    return matches.map((match) => ({
      slice_idx: Number(match.metadata?.slice_idx ?? match.id),
      vector_score: Number(match.score || 0),
    })).filter((match) => Number.isInteger(match.slice_idx) && match.slice_idx >= 0);
  }
  // Fallback: exact cosine scan over embeddings in Neon.
  const rows = await neonQuery(env, `
    SELECT slice_idx, 1 - (vec <=> $1::vector) AS vector_score
    FROM embeddings
    ORDER BY vec <=> $1::vector
    LIMIT $2
  `, [`[${vector.join(",")}]`, Math.min(candidateLimit, 50)]);
  return rows.map((row) => ({
    slice_idx: Number(row.slice_idx),
    vector_score: Number(row.vector_score || 0),
  })).filter((match) => Number.isInteger(match.slice_idx) && match.slice_idx >= 0);
}



// Semantic entity seeds: question vector vs entity-description vectors in
// the Pinecone "entities" namespace (standard GraphRAG local search seed
// matching). Silent empty on any failure or before the namespace is filled.
async function semanticEntitySeeds(env, query) {
  if (!env.PINECONE_API_KEY || !env.PINECONE_INDEX_HOST) return [];
  const vector = await embedQuery(env, query);
  if (!vector) return [];
  const matches = await pineconeQuery(env, vector, 8, "entities");
  const hits = matches
    .map((match) => ({
      id: Number(match.metadata?.entity_id ?? String(match.id).replace(/^ent_/, "")),
      score: Number(match.score || 0),
    }))
    .filter((hit) => Number.isInteger(hit.id) && hit.id > 0 && hit.score >= 0.5)
    .slice(0, 5);
  if (!hits.length) return [];
  const rows = await neonQuery(env, `
    SELECT id, name, type, mention_count, description
    FROM entities WHERE id = ANY($1::int[])
  `, [pgIntArray(hits.map((hit) => hit.id))]);
  const byId = new Map(rows.map((row) => [Number(row.id), row]));
  return hits.filter((hit) => byId.has(hit.id)).map((hit) => {
    const row = byId.get(hit.id);
    return {
      id: hit.id, name: row.name, type: row.type,
      mention_count: Number(row.mention_count || 0),
      description: row.description || "",
      match: "semantic", score: Number(hit.score.toFixed(4)),
    };
  });
}

// Entity-seed route (standard GraphRAG local search): match entity
// names/aliases occurring in the question, expand two hops over
// entity_relations, and boost slices mentioning seed/neighbor entities.
// Any failure returns null so the other five routes are unaffected.
async function entityRoute(env, query) {
  const candidates = new Set();
  for (const segment of String(query).toLowerCase().match(/[\u4e00-\u9fff]+/g) || []) {
    for (let len = Math.min(segment.length, 12); len >= 3; len -= 1) {
      for (let i = 0; i + len <= segment.length; i += 1) candidates.add(segment.slice(i, i + len));
    }
  }
  for (const token of String(query).toLowerCase().match(/[a-z0-9][a-z0-9_.-]*/g) || []) {
    if (token.length >= 3) candidates.add(token);
  }
  const cand = [...candidates].slice(0, 400);
  const semanticSeeds = await semanticEntitySeeds(env, query).catch(() => []);
  const seedRows = cand.length ? await neonQuery(env, `
    SELECT e.id, e.name, e.type, e.mention_count, e.description,
           max(length(a.alias_norm)) AS match_len
    FROM entity_aliases a
    JOIN entities e ON e.id = a.entity_id
    WHERE a.alias_norm = ANY($1::text[])
    GROUP BY e.id, e.name, e.type, e.mention_count, e.description
    ORDER BY match_len DESC, e.mention_count DESC
    LIMIT 8
  `, [pgTextArray(cand)]) : [];
  const lexicalSeeds = seedRows.map((row) => ({
    id: Number(row.id), name: row.name, type: row.type,
    mention_count: Number(row.mention_count || 0),
    description: row.description || "",
    match: "lexical",
  }));
  const seenSeedIds = new Set(lexicalSeeds.map((seed) => seed.id));
  const seeds = [...lexicalSeeds,
    ...semanticSeeds.filter((seed) => !seenSeedIds.has(seed.id))].slice(0, 10);
  if (!seeds.length) return null;
  const seedIds = seeds.map((seed) => seed.id);
  const relQuery = (ids, limit) => neonQuery(env, `
    SELECT r.src_id, r.dst_id, r.rel, r.note, r.slice_idx, r.source,
           es.name AS src_name, ed.name AS dst_name
    FROM entity_relations r
    JOIN entities es ON es.id = r.src_id
    JOIN entities ed ON ed.id = r.dst_id
    WHERE r.src_id = ANY($1::int[]) OR r.dst_id = ANY($1::int[])
    ORDER BY CASE WHEN r.source = 'new' THEN 0 ELSE 1 END
    LIMIT $2
  `, [pgIntArray(ids), limit]);
  const firstHop = await relQuery(seedIds, 40);
  const neighborIds = unique(firstHop.flatMap((row) => [Number(row.src_id), Number(row.dst_id)]))
    .filter((id) => !seedIds.includes(id)).slice(0, 24);
  const secondHop = neighborIds.length ? await relQuery(neighborIds, 20) : [];
  const mentionIds = unique([...seedIds, ...neighborIds]).slice(0, 32);
  const mentionRows = await neonQuery(env, `
    SELECT slice_idx, count(*)::int AS hits,
           sum(CASE WHEN entity_id = ANY($2::int[]) THEN 2 ELSE 1 END)::int AS weight
    FROM entity_mentions
    WHERE entity_id = ANY($1::int[])
    GROUP BY slice_idx
    ORDER BY weight DESC, hits DESC
    LIMIT 40
  `, [pgIntArray(mentionIds), pgIntArray(seedIds)]);
  const communities = await neonQuery(env, `
    SELECT id, name, summary, doc_count
    FROM entity_communities
    WHERE name LIKE $1 ESCAPE '\\' OR summary LIKE $1 ESCAPE '\\'
    ORDER BY doc_count DESC
    LIMIT 3
  `, [`%${seeds[0].name.replace(/[\\%_]/g, "\\$&")}%`]).catch(() => []);
  return { seeds, edges: [...firstHop, ...secondHop], mentionRows, communities };
}

async function retrieve(env, query, topK) {
  const terms = extractQueryTerms(query);
  const candidateLimit = Math.max(topK * 6, 40);

  // Independent recalls run in parallel: keyword FTS, alias expansion, and
  // semantic vector search (Workers AI embedding + Pinecone).
  const [initialRows, expansion, vectorHits, entity] = await Promise.all([
    ftsSearch(env, terms, candidateLimit),
    expandTerms(env, terms),
    vectorSearch(env, query, candidateLimit).catch(() => []),
    entityRoute(env, query).catch(() => null),
  ]);
  const { expandedTerms, matchedEntities } = expansion;
  const expandedRows = expandedTerms.length > terms.length
    ? await ftsSearch(env, expandedTerms, candidateLimit)
    : [];

  const bySlice = new Map();
  const addCandidate = (row, bonus) => {
    const existing = bySlice.get(row.slice_idx);
    const bm25Score = -Number(row.bm25_score || 0) + bonus;
    if (!existing || bm25Score > existing.bm25Score) {
      bySlice.set(row.slice_idx, { row, bm25Score });
    }
  };
  initialRows.forEach((row) => addCandidate(row, 2));
  expandedRows.forEach((row) => addCandidate(row, 0));

  // Optional semantic recall: Workers AI embeds the question and Neon does
  // an exact pgvector cosine scan; without env.AI this is keyword-only.
  let vectorUsed = false;
  try {
    const missing = vectorHits.filter((hit) => !bySlice.has(hit.slice_idx));
    if (missing.length) {
      const ids = missing.map((hit) => hit.slice_idx);
      const rows = await neonQuery(env, `
        SELECT
          s.slice_idx, s.slice_id, s.doc_id, s.p_idx, s.page_range, s.title_zh,
          s.summary_zh, s.tags_json, s.node_id,
          p.short_label, p.title_zh AS paper_title_zh, p.authors, p.year,
          p.journal, p.doi, p.drive_url, 0 AS bm25_score
        FROM slices s
        JOIN papers p ON p.p_idx = s.p_idx
        WHERE s.slice_idx = ANY($1::int[])
      `, [pgIntArray(ids)]);
      const scoreById = new Map(missing.map((hit) => [hit.slice_idx, hit.vector_score]));
      for (const row of rows) {
        bySlice.set(row.slice_idx, {
          row,
          bm25Score: 8 + (scoreById.get(row.slice_idx) || 0) * 10,
        });
      }
    }
    vectorUsed = vectorHits.length > 0;
  } catch {
    vectorUsed = false;
  }

  
// Semantic entity seeds: question vector vs entity-description vectors in
// the Pinecone "entities" namespace (standard GraphRAG local search seed
// matching). Silent empty on any failure or before the namespace is filled.
async function semanticEntitySeeds(env, query) {
  if (!env.PINECONE_API_KEY || !env.PINECONE_INDEX_HOST) return [];
  const vector = await embedQuery(env, query);
  if (!vector) return [];
  const matches = await pineconeQuery(env, vector, 8, "entities");
  const hits = matches
    .map((match) => ({
      id: Number(match.metadata?.entity_id ?? String(match.id).replace(/^ent_/, "")),
      score: Number(match.score || 0),
    }))
    .filter((hit) => Number.isInteger(hit.id) && hit.id > 0 && hit.score >= 0.5)
    .slice(0, 5);
  if (!hits.length) return [];
  const rows = await neonQuery(env, `
    SELECT id, name, type, mention_count, description
    FROM entities WHERE id = ANY($1::int[])
  `, [pgIntArray(hits.map((hit) => hit.id))]);
  const byId = new Map(rows.map((row) => [Number(row.id), row]));
  return hits.filter((hit) => byId.has(hit.id)).map((hit) => {
    const row = byId.get(hit.id);
    return {
      id: hit.id, name: row.name, type: row.type,
      mention_count: Number(row.mention_count || 0),
      description: row.description || "",
      match: "semantic", score: Number(hit.score.toFixed(4)),
    };
  });
}

// Entity-seed route: slices mentioning seed/neighbor entities join the
  // candidate pool (or get boosted) with weight from mention hits.
  if (entity?.mentionRows?.length) {
    try {
      const weightBySlice = new Map(entity.mentionRows.map(
        (row) => [Number(row.slice_idx), Number(row.weight || 1)]));
      const missingIds = [...weightBySlice.keys()].filter((id) => !bySlice.has(id));
      if (missingIds.length) {
        const rows = await neonQuery(env, `
          SELECT
            s.slice_idx, s.slice_id, s.doc_id, s.p_idx, s.page_range, s.title_zh,
            s.summary_zh, s.tags_json, s.node_id,
            p.short_label, p.title_zh AS paper_title_zh, p.authors, p.year,
            p.journal, p.doi, p.drive_url, 0 AS bm25_score
          FROM slices s
          JOIN papers p ON p.p_idx = s.p_idx
          WHERE s.slice_idx = ANY($1::int[])
        `, [pgIntArray(missingIds)]);
        for (const row of rows) {
          bySlice.set(row.slice_idx, {
            row,
            bm25Score: 5 + Math.min(weightBySlice.get(row.slice_idx) || 1, 6),
          });
        }
      }
      for (const [sliceIdx, weight] of weightBySlice) {
        const existing = bySlice.get(sliceIdx);
        if (existing) existing.bm25Score += Math.min(weight, 6) * 0.8;
      }
    } catch { /* entity route is additive; ignore failures */ }
  }

  const result = { results: [...bySlice.values()].map((item) => ({
    ...item.row,
    bm25_score: -item.bm25Score,
  })) };
  if (!result.results.length) {
    return {
      terms, expandedTerms, matchedEntities, vectorUsed,
      entitySeeds: entity?.seeds || [],
      slices: [], graphEdges: [], communities: [], conflicts: [],
    };
  }

  const queryLower = query.toLowerCase();
  const scored = (result.results || []).map((row) => {
    const tags = parseTags(row.tags_json);
    const blob = `${row.title_zh || ""} ${row.summary_zh || ""} ${tags.join(" ")} ${row.paper_title_zh || ""}`.toLowerCase();
    const exactTerms = terms.filter((term) => term.length >= 2 && blob.includes(term.toLowerCase())).length;
    const phraseBonus = queryLower.length >= 4 && blob.includes(queryLower) ? 4 : 0;
    return {
      row,
      tags,
      score: -Number(row.bm25_score || 0) + exactTerms * 1.5 + phraseBonus,
    };
  }).sort((a, b) => b.score - a.score);

  const slices = [];
  const perPaper = new Map();
  for (const item of scored) {
    const count = perPaper.get(item.row.p_idx) || 0;
    if (count >= 2) continue;
    perPaper.set(item.row.p_idx, count + 1);
    const row = item.row;
    slices.push({
      slice_idx: row.slice_idx,
      slice_id: row.slice_id,
      doc_id: row.doc_id,
      page_range: row.page_range,
      title_zh: row.title_zh,
      summary_zh: row.summary_zh,
      tags: item.tags,
      node_id: row.node_id,
      deep_link: `${SITE_BASE_URL}#tag-${row.node_id}`,
      score: Number(item.score.toFixed(4)),
      paper: {
        short_label: row.short_label,
        title_zh: row.paper_title_zh,
        authors: row.authors,
        year: row.year,
        journal: row.journal,
        doi: row.doi,
        drive_url: row.drive_url,
      },
    });
    if (slices.length >= topK) break;
  }

  const graphEdges = [];
  const seenEdges = new Set();
  const communities = [];
  const seenCommunities = new Set();

  if (entity?.edges?.length) {
    for (const row of entity.edges) {
      const key = [row.src_name, row.rel, row.dst_name, "entity", row.slice_idx].join("\u0000");
      if (seenEdges.has(key)) continue;
      seenEdges.add(key);
      graphEdges.push({
        src: row.src_name,
        rel_type: ["drives", "supports", "constrains", "compares", "risks"].includes(row.rel) ? row.rel : "entity",
        rel_label: row.rel,
        dst: row.dst_name,
        note_zh: row.note,
        layer: "entity",
        src_node_id: null,
        dst_node_id: null,
        slice_id: null,
        doc_id: null,
        weight: 1,
      });
    }
  }
  if (entity?.communities?.length) {
    for (const row of entity.communities) {
      const id = `entity-${row.id}`;
      if (seenCommunities.has(id)) continue;
      seenCommunities.add(id);
      communities.push({
        id,
        name: row.name,
        full_chain: row.name,
        doc_count: row.doc_count,
        slice_count: null,
        summary_zh: row.summary,
        url: SITE_BASE_URL,
      });
    }
  }

  const positive = new Map();
  const negative = new Map();
  for (const edge of graphEdges) {
    const target = ["drives", "supports"].includes(edge.rel_type)
      ? positive
      : ["constrains", "risks"].includes(edge.rel_type) ? negative : null;
    if (!target) continue;
    if (!target.has(edge.dst)) target.set(edge.dst, []);
    target.get(edge.dst).push(edge);
  }
  const conflicts = [...positive.keys()]
    .filter((concept) => negative.has(concept))
    .slice(0, 4)
    .map((concept) => ({
      concept,
      positive: positive.get(concept).slice(0, 2),
      negative_or_risk: negative.get(concept).slice(0, 2),
    }));

  return {
    terms,
    expandedTerms,
    matchedEntities,
    vectorUsed,
    entitySeeds: entity?.seeds || [],
    slices,
    graphEdges: graphEdges.slice(0, 24),
    communities,
    conflicts,
  };
}

function extractiveAnswer(query, retrieval) {
  if (!retrieval.slices.length) return "";
  const lines = ["## 核心结论"];
  if (retrieval.communities.length) {
    lines.push(`${retrieval.communities[0].summary_zh} [1]`);
  } else {
    lines.push(`与“${query}”直接相关的文献主要从以下几个方面展开，结论需要结合具体国家、时期和制度条件理解。 [1]`);
  }
  lines.push("", "## 文献证据");
  retrieval.slices.slice(0, 5).forEach((slice, index) => {
    const summary = String(slice.summary_zh || "").trim();
    lines.push(`- **${slice.title_zh || slice.paper.title_zh || "相关段落"}**：${summary.slice(0, 220)}${summary.length > 220 ? "……" : ""} [${index + 1}]`);
  });
  if (retrieval.graphEdges.length) {
    lines.push("", "## 关系链");
    for (const edge of retrieval.graphEdges.slice(0, 6)) {
      lines.push(`- ${edge.src} —${edge.rel_label}→ ${edge.dst}${edge.note_zh ? `：${edge.note_zh}` : ""}`);
    }
  }
  if (retrieval.conflicts.length) {
    lines.push("", "## 张力与分歧");
    for (const conflict of retrieval.conflicts) {
      const pos = conflict.positive.map((edge) => `${edge.src}${edge.rel_label}`).join("；");
      const neg = conflict.negative_or_risk.map((edge) => `${edge.src}${edge.rel_label}`).join("；");
      lines.push(`- 围绕“${conflict.concept}”，正向作用包括${pos}；制约或风险包括${neg}。`);
    }
  }
  return lines.join("\n");
}

function buildPrompt(query, retrieval) {
  const lines = [
    "你是一位严谨的中东研究学术助理。只能依据下面检索到的证据回答，不得编造文献、数字或观点。",
    "用中文回答。先给出核心结论，再分点展开逻辑链条；每个关键判断句末标注对应证据的序号，形如 [1]、[2]。",
    "如果证据中同时存在驱动/支撑与制约/风险，明确写出张力。证据不足时直接说明。",
    "不要输出参考文献列表，页面会单独展示相关文献卡片。",
    "",
    `问题：${query}`,
    "",
    ...(retrieval.entitySeeds?.some((seed) => seed.description)
      ? ["【相关实体】",
         ...retrieval.entitySeeds.filter((seed) => seed.description)
           .slice(0, 5).map((seed) => `- ${seed.name}：${seed.description}`),
         ""]
      : []),
    "【主题社区概况】",
    ...retrieval.communities.map((community) => `- ${community.summary_zh}`),
    "",
    "【文献段落证据】",
  ];
  retrieval.slices.forEach((slice, index) => {
    lines.push(
      `[${index + 1}] ${slice.paper.short_label || ""} (${slice.paper.year || ""}, ${slice.page_range || ""}) | ${slice.title_zh || ""}`,
      `摘要：${slice.summary_zh || ""}`,
      `标签：${slice.tags.join("、")}`,
    );
  });
  lines.push("", "【关系链】");
  for (const edge of retrieval.graphEdges.slice(0, 15)) {
    lines.push(`- ${edge.src} —[${edge.rel_label}]→ ${edge.dst}：${edge.note_zh || ""}`);
  }
  return lines.join("\n");
}

// The page shows slice cards separately; citation codes [n] in the answer
// jump to those cards. Strip any trailing reference list the model adds.
function stripReferenceList(text) {
  // Some models emit full-width citation brackets 【n】; the page only
  // recognizes [n] for click-to-card jumps. Normalize before returning.
  const normalized = String(text || "")
    .replace(/【(\d{1,2})】/g, "[$1]")
    .replace(/\[编号\]|【编号】|（社区：名称）/g, "");
  const lines = normalized.split(/\r?\n/);
  const cut = lines.findIndex((line) =>
    /^\s*(#{1,4}\s*)?(\*\*)?(参考文献|参考资料|引用文献|文献列表|References)(\*\*)?\s*[:：]?\s*$/.test(line));
  return (cut >= 0 ? lines.slice(0, cut) : lines).join("\n").trim();
}

async function tryNous(env, prompt) {
  const baseUrl = String(env.LLM_BASE_URL || DEFAULT_LLM_BASE_URL).replace(/\/$/, "");
  const response = await fetch(`${baseUrl}/chat/completions`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.LLM_API_KEY}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: env.LLM_MODEL || DEFAULT_LLM_MODEL,
      messages: [
        { role: "system", content: "你只依据用户提供的文献证据作答，并保留证据序号引用，形如 [1]。" },
        { role: "user", content: prompt },
      ],
      temperature: 0.2,
      max_tokens: 1200,
      // Nous gateway rejects requests without a user tag (400 missing tags).
      tags: ["user=literature-middle-east"],
    }),
  });
  if (!response.ok) {
    const detail = (await response.text().catch(() => "")).slice(0, 300);
    throw new Error(`LLM request failed: ${response.status} ${detail}`);
  }
  const payload = await response.json();
  const text = payload?.choices?.[0]?.message?.content || "";
  return String(text).trim() ? { answer: stripReferenceList(text), answerMode: "nous_llm" } : null;
}

async function tryWorkersAi(env, prompt, maxTokens = 1200) {
  const model = env.WORKERS_AI_MODEL || DEFAULT_WORKERS_AI_MODEL;
  const result = await env.AI.run(model, {
    messages: [
      { role: "system", content: "你只依据用户提供的文献证据作答，并保留证据序号引用，形如 [1]。" },
      { role: "user", content: prompt },
    ],
    temperature: 0.2,
    max_tokens: maxTokens,
  });
  const text = typeof result === "string"
    ? result
    : result?.response || result?.result?.response || result?.choices?.[0]?.message?.content || "";
  return String(text).trim() ? { answer: stripReferenceList(text), answerMode: "workers_ai" } : null;
}


function isMacroQuery(query) {
  return MACRO_HINTS.some((hint) => String(query).includes(hint));
}

function withTimeout(promise, ms) {
  return Promise.race([
    promise,
    new Promise((_, reject) => setTimeout(() => reject(new Error("timeout")), ms)),
  ]);
}

// Global search (standard GraphRAG): for macro questions, map over ALL
// named community summaries in batches, then feed the partial summaries
// into the reduce prompt. Any failure/timeout returns null and the caller
// falls back to the normal community route.
async function globalCommunityMap(env, query) {
  if (!env.AI || typeof env.AI.run !== "function") return null;
  const rows = await neonQuery(env, `
    SELECT id, name, summary, doc_count FROM entity_communities
    WHERE summary IS NOT NULL AND summary <> ''
    ORDER BY level, doc_count DESC
  `);
  if (!rows.length) return null;
  const batches = [];
  for (let i = 0; i < rows.length; i += 21) batches.push(rows.slice(i, i + 21));
  const partials = new Array(batches.length).fill("");
  let next = 0;
  const worker = async () => {
    while (next < batches.length) {
      const index = next;
      next += 1;
      const batch = batches[index];
      const prompt = [
        "下面是文献库若干主题社区的摘要。只提取与问题相关的要点，每条注明社区名称；无关社区直接忽略。没有相关内容就只回复「无」。",
        `问题：${query}`,
        "",
        ...batch.map((row) => `【社区：${row.name}】${row.summary}`),
      ].join("\n");
      const result = await withTimeout(tryWorkersAi(env, prompt, 600), 30000)
        .catch(() => null);
      if (result?.answer && result.answer.trim() !== "无") {
        partials[index] = result.answer.trim();
      }
    }
  };
  await withTimeout(
    Promise.all([worker(), worker(), worker()]), 75000).catch(() => null);
  const filled = partials.filter(Boolean);
  if (!filled.length) return null;
  return { text: filled.join("\n"), communities: rows.length, batches: filled.length };
}

async function preparePrompt(env, query, retrieval) {
  let prompt = buildPrompt(query, retrieval);
  retrieval.globalSearch = null;
  if (isMacroQuery(query)) {
    const globalMap = await globalCommunityMap(env, query).catch(() => null);
    if (globalMap) {
      retrieval.globalSearch = {
        communities: globalMap.communities, batches: globalMap.batches,
      };
      prompt += [
        "",
        "【社区全局汇总（社区证据）】",
        "以下是对全部主题社区摘要的分批汇总。引用社区证据时在句末括注该社区的名称；文献判断仍标注段落证据序号，形如 [1]。",
        globalMap.text,
      ].join("\n");
    }
  }
  return prompt;
}

async function synthesizeAnswer(env, query, retrieval) {
  const prompt = await preparePrompt(env, query, retrieval);
  // Workers AI 8B is primary (evidence does the heavy lifting; the model only
  // connects and polishes). Nous is the backup when its key is configured;
  // LLM_PROVIDER=nous swaps the order.
  const attempts = [];
  const nous = env.LLM_API_KEY ? () => tryNous(env, prompt) : null;
  const workers = env.AI && typeof env.AI.run === "function" ? () => tryWorkersAi(env, prompt) : null;
  if (env.LLM_PROVIDER === "nous") attempts.push(nous, workers);
  else attempts.push(workers, nous);
  for (const attempt of attempts) {
    if (!attempt) continue;
    try {
      const result = await attempt();
      if (result) return retrieval.globalSearch
        ? { ...result, answerMode: `${result.answerMode}_global` } : result;
    } catch (error) {
      env.__llmError = String(error?.message || error).slice(0, 400);
    }
  }
  return { answer: extractiveAnswer(query, retrieval), answerMode: "extractive" };
}


// ---- Streaming generation (SSE) ----
// Workers AI with stream:true returns an SSE ReadableStream of
// data: {"response": "..."} chunks. Nous/OpenAI-compatible streams
// data: {"choices":[{"delta":{"content":"..."}}]}. Both are normalized
// to plain text deltas here.
async function* parseSseDeltas(stream, pick) {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, idx).trim();
      buffer = buffer.slice(idx + 1);
      if (!line.startsWith("data:")) continue;
      const data = line.slice(5).trim();
      if (!data || data === "[DONE]") continue;
      try {
        const text = pick(JSON.parse(data));
        if (text) yield text;
      } catch { /* ignore partial/non-JSON keepalive lines */ }
    }
  }
}

async function* streamWorkersAi(env, prompt) {
  const model = env.WORKERS_AI_MODEL || DEFAULT_WORKERS_AI_MODEL;
  const stream = await env.AI.run(model, {
    messages: [
      { role: "system", content: "你只依据用户提供的文献证据作答，并保留证据序号引用，形如 [1]。" },
      { role: "user", content: prompt },
    ],
    temperature: 0.2,
    max_tokens: 1200,
    stream: true,
  });
  if (!stream || typeof stream.getReader !== "function") {
    throw new Error("Workers AI did not return a stream");
  }
  yield* parseSseDeltas(stream, (j) =>
    j?.response || j?.choices?.[0]?.delta?.content || "");
}

async function* streamNous(env, prompt) {
  const baseUrl = String(env.LLM_BASE_URL || DEFAULT_LLM_BASE_URL).replace(/\/$/, "");
  const response = await fetch(`${baseUrl}/chat/completions`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.LLM_API_KEY}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      model: env.LLM_MODEL || DEFAULT_LLM_MODEL,
      messages: [
        { role: "system", content: "你只依据用户提供的文献证据作答，并保留证据序号引用，形如 [1]。" },
        { role: "user", content: prompt },
      ],
      temperature: 0.2,
      max_tokens: 1200,
      stream: true,
      tags: ["user=literature-middle-east"],
    }),
  });
  if (!response.ok || !response.body) {
    const detail = (await response.text().catch(() => "")).slice(0, 300);
    throw new Error(`LLM request failed: ${response.status} ${detail}`);
  }
  yield* parseSseDeltas(response.body, (j) =>
    j?.choices?.[0]?.delta?.content || j?.response || "");
}

// Yields {type:"delta",text} then {type:"done",answer,answerMode}.
// Three-level fallback: primary stream -> backup stream -> extractive.
// A stream that fails after emitting text is not retried (would duplicate).
async function* synthesizeAnswerStream(env, query, retrieval) {
  const prompt = await preparePrompt(env, query, retrieval);
  const suffix = retrieval.globalSearch ? "_global" : "";
  const attempts = [];
  const nous = env.LLM_API_KEY
    ? { mode: "nous_llm", gen: () => streamNous(env, prompt) } : null;
  const workers = env.AI && typeof env.AI.run === "function"
    ? { mode: "workers_ai", gen: () => streamWorkersAi(env, prompt) } : null;
  if (env.LLM_PROVIDER === "nous") attempts.push(nous, workers);
  else attempts.push(workers, nous);
  for (const attempt of attempts) {
    if (!attempt) continue;
    let full = "";
    try {
      for await (const delta of attempt.gen()) {
        full += delta;
        yield { type: "delta", text: delta };
      }
    } catch (error) {
      env.__llmError = String(error?.message || error).slice(0, 400);
      if (full.trim()) {
        yield { type: "done", answer: stripReferenceList(full), answerMode: attempt.mode + suffix };
        return;
      }
      continue;
    }
    if (full.trim()) {
      yield { type: "done", answer: stripReferenceList(full), answerMode: attempt.mode + suffix };
      return;
    }
  }
  const answer = extractiveAnswer(query, retrieval);
  yield { type: "delta", text: answer };
  yield { type: "done", answer, answerMode: "extractive" };
}

function retrievalPayload(query, retrieval) {
  return {
    query,
    slices: retrieval.slices,
    evidence: retrieval.slices,
    graph_edges: retrieval.graphEdges,
    edges: retrieval.graphEdges,
    communities: retrieval.communities,
    conflict_perspectives: retrieval.conflicts,
    matched_canonical_entities: retrieval.matchedEntities,
    entity_seeds: (retrieval.entitySeeds || []).map((seed) => ({
      name: seed.name, type: seed.type, mention_count: seed.mention_count,
      match: seed.match || "lexical",
      ...(seed.score != null ? { score: seed.score } : {}),
    })),
    query_terms: retrieval.terms.slice(0, 12),
    mode: retrieval.vectorUsed ? "pinecone_neon_graph" : "neon_fts_alias_graph",
    vector_index_active: retrieval.vectorUsed,
  };
}

export async function handleQuery(request, env) {
  if (!env.DATABASE_URL) {
    return jsonResponse({
      error: "DATABASE_URL secret (Neon Postgres connection string) is not configured.",
      answer: "",
      slices: [],
    }, 503);
  }

  const url = new URL(request.url);
  let query = url.searchParams.get("q") || url.searchParams.get("query") || "";
  let llm = ["1", "true", "yes"].includes(String(url.searchParams.get("llm") || "").toLowerCase());
  let topK = Number(url.searchParams.get("top_k") || url.searchParams.get("topK") || 8);
  let stream = ["1", "true", "yes"].includes(String(url.searchParams.get("stream") || "").toLowerCase());

  if (request.method === "POST") {
    let body = {};
    try {
      body = await request.json();
    } catch {
      return jsonResponse({ error: "Request body must be JSON.", answer: "", slices: [] }, 400);
    }
    query = body.query || body.q || query;
    llm = body.llm === true || body.llm === 1 || body.llm === "1" || llm;
    topK = Number(body.top_k || body.topK || topK);
    stream = body.stream === true || body.stream === 1 || body.stream === "1" || stream;
  }

  query = String(query || "").trim();
  if (!query) {
    return jsonResponse({ error: "Missing query parameter q.", answer: "", slices: [] }, 400);
  }
  if (query.length > 500) {
    return jsonResponse({ error: "Query is too long.", answer: "", slices: [] }, 400);
  }
  topK = Math.max(1, Math.min(12, Number.isFinite(topK) ? Math.floor(topK) : 8));

  const retrieval = await retrieve(env, query, topK);

  if (stream && llm && retrieval.slices.length) {
    const encoder = new TextEncoder();
    const body = new ReadableStream({
      async start(controller) {
        const send = (event, data) => controller.enqueue(
          encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`));
        try {
          send("meta", retrievalPayload(query, retrieval));
          for await (const ev of synthesizeAnswerStream(env, query, retrieval)) {
            if (ev.type === "delta") send("delta", { text: ev.text });
            else send("done", {
              answer: ev.answer,
              answer_mode: ev.answerMode,
              global_search: retrieval.globalSearch || null,
              llm_error: env.__llmError || null,
            });
          }
        } catch (error) {
          send("done", {
            answer: extractiveAnswer(query, retrieval),
            answer_mode: "extractive_fallback",
            global_search: retrieval.globalSearch || null,
            llm_error: String(error?.message || error).slice(0, 400),
          });
        } finally {
          controller.close();
        }
      },
    });
    return new Response(body, {
      headers: {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
      },
    });
  }

  let answer = "";
  let answerMode = "none";
  if (retrieval.slices.length) {
    if (llm) {
      try {
        ({ answer, answerMode } = await synthesizeAnswer(env, query, retrieval));
      } catch {
        answer = extractiveAnswer(query, retrieval);
        answerMode = "extractive_fallback";
      }
    } else {
      answer = extractiveAnswer(query, retrieval);
      answerMode = "extractive";
    }
  }

  return jsonResponse({
    ...retrievalPayload(query, retrieval),
    answer,
    answer_mode: answerMode,
    global_search: retrieval.globalSearch || null,
    llm_error: env.__llmError || null,
  });
}

export function handleHealth(env) {
  return jsonResponse({
    ok: Boolean(env.DATABASE_URL),
    database_url_configured: Boolean(env.DATABASE_URL),
    workers_ai_binding: Boolean(env.AI),
    embedding_model: env.EMBEDDING_MODEL || DEFAULT_EMBEDDING_MODEL,
    llm_secret_configured: Boolean(env.LLM_API_KEY),
    llm_base_url: env.LLM_BASE_URL || DEFAULT_LLM_BASE_URL,
    llm_model: env.LLM_MODEL || DEFAULT_LLM_MODEL,
  }, env.DATABASE_URL ? 200 : 503);
}
