import test from "node:test";
import assert from "node:assert/strict";
import { extractQueryTerms, handleHealth, handleQuery } from "../cloudflare/me/functions/_lib/graphrag.js";

// Fake connection string only; the /sql endpoint is mocked below.
const DATABASE_URL =
  "postgresql://user:pass@ep-test-123456.ap-southeast-1.aws.neon.tech/neondb?sslmode=require";
const NEON_SQL_URL = "https://api.ap-southeast-1.aws.neon.tech/sql";

const FTS_ROW = {
  slice_idx: 0,
  slice_id: "doc1_s01",
  doc_id: "doc1",
  p_idx: 0,
  page_range: "pp. 1-2",
  title_zh: "水资源短缺与政局稳定",
  summary_zh: "水资源短缺会通过粮食价格和社会不满影响政局稳定。",
  tags_json: '["水资源短缺","政局稳定"]',
  node_id: "n123",
  short_label: "Example (2024)",
  paper_title_zh: "中东水政治",
  authors: "Example",
  year: 2024,
  journal: "Journal",
  doi: "10.0000/example",
  drive_url: "https://drive.google.com/file/d/example/view",
  bm25_score: -10,
};

// A slice only reachable through vector recall (not in the FTS results).
const VECTOR_ROW = {
  ...FTS_ROW,
  slice_idx: 1,
  slice_id: "doc2_s01",
  doc_id: "doc2",
  p_idx: 1,
  title_zh: "干旱与粮食安全",
  summary_zh: "干旱推高粮食价格，加剧社会不满。",
  tags_json: '["干旱","粮食安全"]',
  node_id: "n456",
  bm25_score: 0,
};

// Install a fetch mock that answers Neon SQL-over-HTTP by SQL content and
// the Nous chat-completions endpoint. Returns the recorded Neon requests.
function mockFetch({ llmContent } = {}) {
  const neonRequests = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options = {}) => {
    if (url === "https://inference-api.nousresearch.com/v1/chat/completions") {
      neonRequests.llmBody = JSON.parse(options.body);
      return Response.json({
        choices: [{ message: { content: llmContent || "水资源短缺会放大政局风险。[1]" } }],
      });
    }
    assert.equal(url, NEON_SQL_URL);
    assert.equal(options.headers["Neon-Connection-String"], DATABASE_URL);
    const { query: sql, params } = JSON.parse(options.body);
    neonRequests.push({ sql, params });

    let rows = [];
    if (sql.includes("FROM equiv_groups")) {
      rows = [];
    } else if (sql.includes("search_tsv @@")) {
      rows = [FTS_ROW];
    } else if (sql.includes("FROM embeddings")) {
      rows = [{ slice_idx: 1, vector_score: 0.9 }];
    } else if (sql.includes("FROM slices s") && sql.includes("ANY($1::int[])")) {
      rows = [VECTOR_ROW];
    } else if (sql.includes("FROM relations") && sql.includes("r.slice_idx = ANY")) {
      rows = [{
        src_name: "水资源短缺",
        rel_type: "risks",
        rel_label: "风险来源",
        dst_name: "政局稳定",
        note_zh: "短缺会放大社会不满。",
        layer: "micro",
        src_node_id: "",
        dst_node_id: "n123",
        slice_idx: 0,
        slice_id: "doc1_s01",
        doc_id: "doc1",
        weight: 1,
      }];
    } else if (sql.includes("FROM relations")) {
      rows = [];
    } else if (sql.includes("FROM communities")) {
      rows = [{
        id: "n123",
        name: "政局稳定",
        full_chain: "中东研究 > 政治 > 政局稳定",
        doc_count: 10,
        slice_count: 20,
        summary_zh: "水安全与政局稳定相互关联。",
        url: "https://literature-on-middle-east-studies.pages.dev/#tag-n123",
      }];
    }
    return Response.json({ rows });
  };
  neonRequests.restore = () => {
    globalThis.fetch = originalFetch;
  };
  return neonRequests;
}

test("extractQueryTerms keeps Chinese bigrams and AI token", () => {
  const terms = extractQueryTerms("沙特2030愿景与AI转型");
  assert.ok(terms.includes("沙特"));
  assert.ok(terms.includes("2030"));
  assert.ok(terms.includes("ai"));
  assert.ok(terms.includes("人工智能"));
});

test("GET /api/query returns frontend answer and slices contract", async () => {
  const neon = mockFetch();
  try {
    const response = await handleQuery(
      new Request("https://example.com/api/query?q=" + encodeURIComponent("水资源短缺如何影响政局稳定") + "&llm=1"),
      { DATABASE_URL },
    );
    assert.equal(response.status, 200);
    const data = await response.json();
    assert.match(data.answer, /水资源短缺/);
    assert.equal(data.slices[0].slice_id, "doc1_s01");
    assert.equal(data.slices[0].node_id, "n123");
    assert.equal(data.graph_edges[0].rel_type, "risks");
    assert.equal(data.mode, "neon_fts_alias_graph");
    assert.equal(data.vector_index_active, false);
    // FTS went to Neon as a quoted-bigram tsquery.
    const fts = neon.find((req) => req.sql.includes("search_tsv @@"));
    assert.ok(fts);
    assert.match(fts.params[0], /'水资'/);
    assert.match(fts.params[0], / \| /);
  } finally {
    neon.restore();
  }
});

test("POST /api/query accepts legacy query body", async () => {
  const neon = mockFetch();
  try {
    const response = await handleQuery(
      new Request("https://example.com/api/query", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query: "水资源短缺", llm: false }),
      }),
      { DATABASE_URL },
    );
    assert.equal(response.status, 200);
    const data = await response.json();
    assert.equal(data.answer_mode, "extractive");
  } finally {
    neon.restore();
  }
});

test("missing DATABASE_URL returns 503", async () => {
  const response = await handleQuery(
    new Request("https://example.com/api/query?q=" + encodeURIComponent("水资源短缺")),
    {},
  );
  assert.equal(response.status, 503);
  const data = await response.json();
  assert.match(data.error, /DATABASE_URL/);
  assert.deepEqual(data.slices, []);
});

test("health reports missing DATABASE_URL", async () => {
  const response = handleHealth({});
  assert.equal(response.status, 503);
  const data = await response.json();
  assert.equal(data.database_url_configured, false);
});

test("health reports configured DATABASE_URL", async () => {
  const response = handleHealth({ DATABASE_URL, AI: {}, LLM_API_KEY: "x" });
  assert.equal(response.status, 200);
  const data = await response.json();
  assert.equal(data.ok, true);
  assert.equal(data.database_url_configured, true);
  assert.equal(data.workers_ai_binding, true);
  assert.equal(data.llm_secret_configured, true);
});

test("vector recall path embeds question and scans Neon embeddings", async () => {
  const neon = mockFetch();
  const aiCalls = [];
  const env = {
    DATABASE_URL,
    AI: {
      async run(model, input) {
        aiCalls.push({ model, input });
        if (input.text) return { data: [[0.1, 0.2, 0.3]] };
        return { response: "不应走到 Workers AI 生成" };
      },
    },
  };
  try {
    const response = await handleQuery(
      new Request("https://example.com/api/query?q=" + encodeURIComponent("水资源短缺如何影响政局稳定")),
      env,
    );
    assert.equal(response.status, 200);
    const data = await response.json();
    assert.equal(data.mode, "pinecone_neon_graph");
    assert.equal(data.vector_index_active, true);
    // The vector-only slice was merged into the results.
    assert.ok(data.slices.some((slice) => slice.slice_id === "doc2_s01"));
    assert.ok(data.slices.some((slice) => slice.slice_id === "doc1_s01"));
    // Embedding used bge-m3 and the vector went to Neon as a pgvector literal.
    assert.equal(aiCalls[0].model, "@cf/baai/bge-m3");
    const vectorQuery = neon.find((req) => req.sql.includes("FROM embeddings"));
    assert.ok(vectorQuery);
    assert.match(vectorQuery.sql, /vec <=> \$1::vector/);
    assert.equal(vectorQuery.params[0], "[0.1,0.2,0.3]");
  } finally {
    neon.restore();
  }
});

test("Nous LLM is used only when LLM_PROVIDER=nous", async () => {
  const neon = mockFetch();
  try {
    const response = await handleQuery(
      new Request("https://example.com/api/query?q=" + encodeURIComponent("水资源短缺") + "&llm=1"),
      { DATABASE_URL, LLM_PROVIDER: "nous", LLM_API_KEY: "test-secret" },
    );
    const data = await response.json();
    assert.equal(data.answer_mode, "nous_llm");
    assert.equal(neon.llmBody.model, "upstage/solar-mini-4-5:free");
  } finally {
    neon.restore();
  }
});
