import test from "node:test";
import assert from "node:assert/strict";
import { extractQueryTerms, handleHealth, handleQuery } from "../cloudflare/me/functions/_lib/graphrag.js";

function mockDb() {
  return {
    prepare(sql) {
      return {
        bind(...args) {
          return {
            async all() {
              if (sql.includes("FROM equiv_groups") && sql.includes("group_id")) {
                return { results: [] };
              }
              if (sql.includes("FROM slices_fts")) {
                return {
                  results: [{
                    slice_idx: 0,
                    slice_idx: 0,
                    slice_id: "doc1_s01",
                    doc_id: "doc1",
                    p_idx: 0,
                    page_range: "pp. 1-2",
                    title_zh: "水资源短缺与政局稳定",
                    summary_zh: "水资源短缺会通过粮食价格和社会不满影响政局稳定。",
                    tags_json: '["水资源短缺","政局稳定"]',
                    node_id: "n123",
                    chain: "中东研究 > 政治 > 政局稳定",
                    short_label: "Example (2024)",
                    paper_title_zh: "中东水政治",
                    authors: "Example",
                    year: 2024,
                    journal: "Journal",
                    doi: "10.0000/example",
                    drive_url: "https://drive.google.com/file/d/example/view",
                    bm25_score: -10,
                  }],
                };
              }
              if (sql.includes("FROM relations") && sql.includes("r.slice_idx IN")) {
                return {
                  results: [{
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
                  }],
                };
              }
              if (sql.includes("FROM relations")) return { results: [] };
              if (sql.includes("FROM communities")) {
                return {
                  results: [{
                    id: "n123",
                    name: "政局稳定",
                    full_chain: "中东研究 > 政治 > 政局稳定",
                    doc_count: 10,
                    slice_count: 20,
                    summary_zh: "水安全与政局稳定相互关联。",
                    url: "https://literature-on-middle-east-studies.pages.dev/#tag-n123",
                  }],
                };
              }
              return { results: [] };
            },
          };
        },
      };
    },
  };
}

test("extractQueryTerms keeps Chinese bigrams and AI token", () => {
  const terms = extractQueryTerms("沙特2030愿景与AI转型");
  assert.ok(terms.includes("沙特"));
  assert.ok(terms.includes("2030"));
  assert.ok(terms.includes("ai"));
  assert.ok(terms.includes("人工智能"));
});

test("GET /api/query returns frontend answer and slices contract", async () => {
  const response = await handleQuery(
    new Request("https://example.com/api/query?q=" + encodeURIComponent("水资源短缺如何影响政局稳定") + "&llm=1"),
    { DB: mockDb() },
  );
  assert.equal(response.status, 200);
  const data = await response.json();
  assert.match(data.answer, /水资源短缺/);
  assert.equal(data.slices[0].slice_id, "doc1_s01");
  assert.equal(data.slices[0].node_id, "n123");
  assert.equal(data.graph_edges[0].rel_type, "risks");
});

test("POST /api/query accepts legacy query body", async () => {
  const response = await handleQuery(
    new Request("https://example.com/api/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query: "水资源短缺", llm: false }),
    }),
    { DB: mockDb() },
  );
  assert.equal(response.status, 200);
  const data = await response.json();
  assert.equal(data.answer_mode, "extractive");
});

test("health reports missing D1 binding", async () => {
  const response = handleHealth({});
  assert.equal(response.status, 503);
});


test("Nous LLM is preferred when LLM_API_KEY secret is configured", async () => {
  const originalFetch = globalThis.fetch;
  let requestBody;
  globalThis.fetch = async (url, options) => {
    assert.equal(url, "https://inference-api.nousresearch.com/v1/chat/completions");
    requestBody = JSON.parse(options.body);
    return Response.json({
      choices: [{ message: { content: "水资源短缺会放大政局风险。[1]" } }],
    });
  };
  try {
    const response = await handleQuery(
      new Request("https://example.com/api/query?q=" + encodeURIComponent("水资源短缺") + "&llm=1"),
      { DB: mockDb(), LLM_API_KEY: "test-secret" },
    );
    const data = await response.json();
    assert.equal(data.answer_mode, "nous_llm");
    assert.equal(requestBody.model, "upstage/solar-mini-4-5:free");
  } finally {
    globalThis.fetch = originalFetch;
  }
});
