# Literature Knowledge Graph — Auto-Sync to Cloudflare Pages

定时将 Google Drive 中的两套只读文献互动知识网增量同步并部署为两个独立的 [Cloudflare Pages](https://developers.cloudflare.com/pages/platform/limits/) 静态网站：

| 网站名称 | Cloudflare Pages 项目名 | 默认访问网址 | Drive 源目录 ID |
| :--- | :--- | :--- | :--- |
| **Literature on Middle East Studies** | `literature-on-middle-east-studies` | `https://literature-on-middle-east-studies.pages.dev` | `1to2zAmb3zlPWHYNMvfFXzMm4vxv1Eh-k` + `shards_me` (`19mKtSIECDc_t-XYfTflHgT0Uy-_Tafnt`) |
| **Literature on Autism Research** | `literature-on-autism-research` | `https://literature-on-autism-research.pages.dev` | `1V1dsevYYd0-CxHfaWo-Fhig3vj1fDuPM` + `shards_autism` (`1KZFYwXcr3eW-H0E52C3NTnv79PPmx-v9`) |

## 核心设计

* **面向 10 万+ 文献规模**：通过 Google Drive API v3 分页接口（`pageSize=1000` + `nextPageToken`）读取分片，规避公开链接抓取的 50 文件上限；结合 `actions/cache` 与 `md5Checksum` 增量比对，已封存分片不重复下载、无更新时不触发部署。
* **零 Git 仓库膨胀**：不将分片文件提交进 GitHub 仓库，由 GitHub Actions 临时拉取后直接通过 [Wrangler Direct Upload](https://developers.cloudflare.com/pages/get-started/direct-upload/) 推送上线。
* **全局只读**：部署产物仅包含 `index.html`、`shards_*/*.js`、`shard_manifest.json` 与 `_headers`，自动跳过 `.json.gz` 主库与 `.py` 构建脚本。

## 所需 GitHub Secrets（Settings → Secrets and variables → Actions）

1. `GOOGLE_SERVICE_ACCOUNT_JSON`：Google Cloud 只读 Service Account 的 JSON 密钥全文（支持原文或 Base64）。
2. `CLOUDFLARE_API_TOKEN`：具有 `Account → Cloudflare Pages → Edit` 权限的 Cloudflare API Token。
3. `CLOUDFLARE_ACCOUNT_ID`：Cloudflare 控制台右侧栏显示的 Account ID。

## 定时频率

默认按 `15 */3 * * *`（每 3 小时第 15 分钟 UTC）自动运行，紧跟每 3 小时 `:45` / `:55` 的网页构建任务；也可在仓库 **Actions** 页面点击 **Run workflow** 手动触发（勾选 `force_deploy` 可强制重新部署）。

## 中东研究 `/api/query`（Pages Function + D1）

中东研究站的 AI 提问框调用同站 Pages Function，不另建独立 Worker：

```text
GET /api/query?q=水资源短缺如何影响中东政局稳定？&llm=1
```

返回 JSON 包含 `answer`、`slices`、`graph_edges`、`communities` 与
`conflict_perspectives`。每条 slice 含直接存储的 `node_id`、
`deep_link=https://literature-on-middle-east-studies.pages.dev/#tag-<node_id>`，
以及 `paper.short_label/title_zh/authors/year/journal/doi/drive_url`。
旧模板的 POST 格式也兼容。`GET /api/health` 可检查绑定状态。

检索全部在服务端完成：FTS5/关键词召回 → 别名与等价词扩展后二次召回 →
关系表 1~2 跳扩圈 → 返回 top 8 段落。D1 只保存调用得到的表和列：
`papers`、`slices`、预分词 `slices_fts`、`relations`、`communities`、
`equiv_groups` 与 `meta`；不保存 1024 维向量，也不保存主题树整表。

### 综合回答模型

默认调用 Nous 的 OpenAI 兼容端点：

- `LLM_BASE_URL=https://inference-api.nousresearch.com/v1`
- `LLM_MODEL=upstage/solar-mini-4-5:free`

`LLM_API_KEY` 必须放在 Cloudflare Pages 的 **Secret** 中，不要提交到仓库，
也不要放进 GitHub Actions 变量。可用 Wrangler 设置：

```bash
npx wrangler pages secret put LLM_API_KEY \
  --project-name=literature-on-middle-east-studies
```

Nous 不可用时依次退回 Workers AI 与带引用的抽取式回答。

### D1 分批导入（免费版）

本机完整数据库约 940 MB，不能整库灌入 D1。精简后约 214 MB，但仍包含
79,562 个段落、124,348 条关系及 FTS5/二级索引写入。D1 Free 每天只有
100,000 行写入额度，因此初次导入必须分批。

仓库的 **Import Middle East GraphRAG into Cloudflare D1** 工作流会：

1. 从 Google Drive 下载语料、HTML、补抽关系与润色社区；
2. 生成 6 个可断点续传的 SQL chunk，每块预计不超过 90,000 行写入；
3. 每次运行只导入下一块，并把进度写回 D1 `meta` 表。

手动运行一次导入第一块。之后把 GitHub Actions 变量
`ME_D1_IMPORT_ENABLED` 设为 `true`，工作流会在每天 00:10 UTC 自动导入
下一块，全部完成后自动停止。Workers Paid 可在手动运行时把
`max_chunks` 调大，一次导入多块。

本地生成 chunk：

```bash
python3 scripts/build_me_d1.py \
  --corpus-dir /path/to/corpus_input \
  --chunk-dir d1_chunks \
  --chunk-write-budget 90000
```

也可以从本机数据库生成，但向量表不会进入 D1：

```bash
python3 scripts/build_me_d1.py \
  --source-db /path/to/me_graphrag.db \
  --chunk-dir d1_chunks
```

### Cloudflare / GitHub 配置

1. 在 Cloudflare **Workers & Pages → D1 SQL database** 新建 `me-graphrag`。
2. 给 GitHub Secret `CLOUDFLARE_API_TOKEN` 增加 **D1 Edit** 权限
   （保留原有 Cloudflare Pages Edit）。
3. 在 GitHub Actions Variables 添加 `ME_D1_DATABASE_ID`（D1 UUID）。
   `ME_D1_DATABASE_NAME` 可选，默认 `me-graphrag`。
4. 可选变量：`ME_LLM_BASE_URL`、`ME_LLM_MODEL`、`ME_WORKERS_AI_MODEL`。

同步脚本会生成 `cloudflare/me/wrangler.generated.toml`（不提交），把
`DB`、`AI` 绑定和普通变量随同站 Pages Function 一起部署。未设置
`ME_D1_DATABASE_ID` 时静态站仍可部署，但 `/api/query` 不可用。

### 可选 Vectorize 语义检索

代码支持可选 `VECTORIZE` 绑定，查询向量由 Workers AI
`@cf/baai/bge-m3` 生成，点积由 Vectorize 完成，Function 不扫描向量。
但 79,562 × 1024 = 81,471,488 个存储维度，远超 Vectorize Free 的
500 万存储维度与每月 3,000 万查询维度；启用前必须确认 Workers Paid
及按查询维度计费的成本。第一版默认不启用，先用 FTS5 + 别名扩展 +
关系扩圈。

如决定启用，先用 `scripts/export_me_vectorize.py` 从本机数据库导出
NDJSON，创建 1024 维 cosine 索引并分批 upsert，再设置 GitHub Actions
变量 `ME_VECTORIZE_INDEX` 为索引名并重新部署。
