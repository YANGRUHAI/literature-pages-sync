# Literature Knowledge Graph — Cloudflare Pages 双站与中东研究 AI 问答

两套只读文献互动知识网部署在 [Cloudflare Pages](https://developers.cloudflare.com/pages/platform/limits/)，源文件保存在 Google Drive，由 GitHub Actions **手动触发**同步部署（无定时任务）：

| 网站名称 | Cloudflare Pages 项目名 | 默认访问网址 | Drive 源目录 ID |
| :--- | :--- | :--- | :--- |
| **Literature on Middle East Studies** | `literature-on-middle-east-studies` | `https://literature-on-middle-east-studies.pages.dev` | `1to2zAmb3zlPWHYNMvfFXzMm4vxv1Eh-k` + `shards_me` (`19mKtSIECDc_t-XYfTflHgT0Uy-_Tafnt`) |
| **Literature on Autism Research** | `literature-on-autism-research` | `https://literature-on-autism-research.pages.dev` | `1V1dsevYYd0-CxHfaWo-Fhig3vj1fDuPM` + `shards_autism` (`1KZFYwXcr3eW-H0E52C3NTnv79PPmx-v9`) |

## 核心设计

* **零 Git 仓库膨胀**：分片文件不提交进 GitHub 仓库，由 GitHub Actions 从 Drive 临时拉取后通过 [Wrangler Direct Upload](https://developers.cloudflare.com/pages/get-started/direct-upload/) 推送上线；结合 `actions/cache` 与 `md5Checksum` 增量比对，无更新时不重复部署。
* **全局只读**：部署产物仅包含 `index.html`、`shards_*/*.js` 与 `_headers`（中东站另含 Pages Function），自动跳过 `.json.gz` 语料与 `.py` 构建脚本。
* **Drive 母本保留**：Google Drive 中的语料分片（`corpus_data_part*.json.gz`）、完整数据库 `me_graphrag.db` 与网站源文件是母本，长期保留不删除；Neon / Pinecone 中只是可重建的服务副本，任何一处损坏都可由导入 workflow 从母本重建。

## 部署（手动触发）

在仓库 **Actions** 页面运行 **Sync Google Drive Literature Sites to Cloudflare Pages**（`sync-cloudflare-pages.yml`），勾选 `force_deploy` 可强制重新部署两站。同步脚本生成 `cloudflare/me/wrangler.generated.toml`（不提交），把 Workers AI 绑定与普通变量随中东站 Pages Function 一起部署。

## 中东研究 `/api/query`（Pages Function + Neon + Pinecone）

中东研究站的 AI 提问框调用同站 Pages Function，不另建独立 Worker：

```text
GET /api/query?q=水资源短缺如何影响中东政局稳定？&llm=1
```

返回 JSON 包含 `answer`、`slices`、`graph_edges`、`communities` 与
`conflict_perspectives`。每条 slice 含 `node_id`、
`deep_link=https://literature-on-middle-east-studies.pages.dev/#tag-<node_id>`，
以及 `paper.short_label/title_zh/authors/year/journal/doi/drive_url`。
旧模板的 POST 格式也兼容。`GET /api/health` 可检查绑定状态。
回答中的 `[编号]` 引用编码在页面上可点击，跳转到对应段落卡片；
回答不附参考文献列表。

### 检索架构（三块分工，均为免费层）

| 组件 | 职责 |
| :--- | :--- |
| Cloudflare Pages + Pages Function | 前端静态站与 `/api/query` 后端逻辑 |
| Neon Postgres | 后端数据：`papers`、`slices`（含中文摘要与全文检索列）、`relations`、`communities`、`equiv_groups` |
| Pinecone | 向量检索：79,562 条段落向量（bge-m3，1024 维，cosine），索引 `me-slices`，metadata 仅 `slice_idx` |
| Workers AI | 问题向量化（`@cf/baai/bge-m3`，与母本向量同源）+ 回答生成主力 |
| Nous（备用） | 回答生成备用通道，见下 |

检索流程：问题经 Workers AI 向量化 → Pinecone 向量召回 + Neon 全文检索
（别名/等价词扩展）混合召回 → 关系表 1~2 跳扩圈 → 返回 top 8 段落卡片。
向量只存 Pinecone，Neon 不保留向量副本；Pinecone 未配置时自动退回
Neon 全文 + 图谱检索（`mode: neon_fts_alias_graph`），网站仍可问答。

### 综合回答模型

回答以检索到的文献证据为主，模型只起连贯与润色作用，温度 0.2，
关键判断句末标注 `[编号]` 引用：

* **主力：Workers AI** `@cf/meta/llama-3.1-8b-instruct-fp8-fast`
  （可用变量 `ME_WORKERS_AI_MODEL` 更换）。免费额度 10,000 Neurons/天，
  向量化消耗可忽略，8B 生成约可支撑每天两百余次提问。
* **备用：Nous** OpenAI 兼容端点
  （`LLM_BASE_URL=https://inference-api.nousresearch.com/v1`，
  `LLM_MODEL=upstage/solar-mini-4-5:free`）。Workers AI 失败时自动切换；
  在 Pages 变量中设置 `LLM_PROVIDER=nous` 可改为 Nous 优先。
  注意：该免费模型为限时推广，**2027-01-06 到期**，到期后需改用付费
  模型名或继续以 Workers AI 为主力。
* 两者都不可用时退回带引用的抽取式回答，不白屏。

## 数据导入（手动触发）

母本更新后，在 Actions 页面依次手动运行：

1. **Import Middle East GraphRAG into Neon**（`import-neon.yml`）：
   从 Drive 下载语料与完整数据库，构建精简后端库，导入 Neon。
2. **Import Middle East embeddings into Pinecone**（`import-pinecone.yml`）：
   同上下载后把 79,562 条向量 upsert 进 Pinecone 索引 `me-slices`
   （不存在时自动创建），日志打印 index host 与向量总数。

导入完成后如 index host 变化，更新变量 `ME_PINECONE_INDEX_HOST` 并重新
运行 sync 部署。日常仅改前端时只需运行 sync，无需重新导入。

> 注：`scripts/build_me_d1.py` 与 `scripts/download_me_d1_sources.py`
> 名字中的 D1 为历史遗留，现为 Neon / Pinecone 导入共用的精简库构建与
> 语料下载脚本，勿删。

## 所需 Secrets 与 Variables（只列名字，值不进仓库）

### GitHub Actions Secrets（Settings → Secrets and variables → Actions）

| 名字 | 用途 |
| :--- | :--- |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Google Cloud 只读 Service Account JSON（原文或 Base64） |
| `CLOUDFLARE_API_TOKEN` | Cloudflare API Token（Pages Edit 权限） |
| `CLOUDFLARE_ACCOUNT_ID` | Cloudflare Account ID |
| `NEON_DATABASE_URL` | Neon Postgres 直连连接串（导入用） |
| `PINECONE_API_KEY` | Pinecone API Key（导入用） |

### GitHub Actions Variables

| 名字 | 用途 |
| :--- | :--- |
| `ME_NEON_ENABLED` | `true` 时 sync 生成 Neon 版 Function 配置 |
| `ME_PINECONE_INDEX_HOST` | Pinecone 索引 host，sync 注入为 `PINECONE_INDEX_HOST` |
| `ME_WORKERS_AI_MODEL` | 可选，覆盖 Workers AI 生成模型 |
| `ME_LLM_BASE_URL` / `ME_LLM_MODEL` | 可选，覆盖 Nous 端点与模型 |

### Cloudflare Pages Secrets（项目 `literature-on-middle-east-studies`，Production）

| 名字 | 用途 |
| :--- | :--- |
| `DATABASE_URL` | Neon Postgres 连接串（Function 查询用） |
| `PINECONE_API_KEY` | Pinecone API Key（Function 向量查询用） |
| `LLM_API_KEY` | Nous API Key（备用生成用） |

密钥只存放在 GitHub / Cloudflare 的 Secret 中，不要提交到仓库，
也不要经聊天传递；新增或轮换时由账号持有人亲自粘贴。
