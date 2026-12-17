# DevFlow AI 架构设计文档

> 版本：v1.0 ｜ 更新日期：2026-10-28
> 配套：`docs/architecture/architecture_diagram.md`（架构图）、`docs/prd.md`（产品需求）

---

## 1. 架构总览

DevFlow AI 是一个全栈 AI Agent，采用**「薄路由 + 厚服务层 + 双存储（关系库 + 向量库）」**的分层架构。核心思想是：**GitHub 数据同步进 PostgreSQL，可复用知识向量化进 Milvus，Agent 通过 RAG 检索证据、通过记忆系统维持跨轮上下文，最终输出结构化建议与安全草稿。**

```mermaid
flowchart TB
    subgraph FE["前端 Next.js 15"]
        Pages["页面路由 chat/issues/pr/ci/rag/knowledge/reports/..."]
        Api["lib/api.ts"]
        Pages --> Api
    end

    subgraph API["FastAPI 路由层（薄）"]
        Chat["chat.py（编排层）"]
        Others["repos/issues/pr/ci/rag/knowledge/skills/evals/..."]
    end

    subgraph SVC["服务层"]
        subgraph AG["Agent 层"]
            ChatAgent["ChatAgent（LangGraph）"]
            Orch["WorkflowOrchestrator（自研依赖图）"]
            Spec["专用 Agent issue/pr_review/ci_debug/report/safety"]
            Skills["SkillRegistry"]
        end
        subgraph MEM["上下文与记忆"]
            Assembler["ContextAssembler"]
            PCM["ProgressiveContextManager"]
            Sealer["SessionSealer"]
            Hub["memory_hub"]
        end
        subgraph RAG["RAG 管线"]
            Chunk["chunking"] --> Embed["embeddings"] --> VS["vector_store"] --> Ret["retrieval"] --> Rerank["rerank"] --> QA["qa"]
        end
        GH["github 同步"] ; LLM["llm 客户端"] ; Comp["context_compression"]
    end

    subgraph STORE["存储"]
        PG[("PostgreSQL（pgvector）")]
        Milvus[("Milvus（etcd + MinIO）")]
    end

    EXT["GitHub REST / LLM API / HuggingFace"]
    MCP["MCP memory_server（stdio）"]

    Api --> Chat & Others
    Chat --> AG & MEM
    ChatAgent --> RAG & MCP & LLM
    Orch --> Spec --> GH
    Assembler & PCM & Sealer --> PG
    Hub --> Milvus
    RAG --> PG & Milvus
    LLM --> EXT ; GH --> EXT ; Embed --> EXT
```

### 技术栈

| 层 | 技术 |
|---|---|
| 前端 | Next.js 15（App Router）+ React 19 + React Query + Tailwind |
| 后端 | FastAPI + SQLAlchemy 2.0 + PostgreSQL（pgvector 镜像） |
| 向量库 | Milvus（依赖 etcd + MinIO） |
| Agent | LangChain / LangGraph |
| LLM | OpenAI 兼容接口，默认 DeepSeek `deepseek-v4-pro` |
| Embedding | 默认 `Qwen/Qwen3-Embedding-0.6B`（1024 维），本地或 API |

---

## 2. 分层职责

| 层 | 职责 | 约束 |
|---|---|---|
| 前端 | 页面渲染、调用 `lib/api.ts` 统一客户端 | 不直接碰数据 |
| 路由层 | 参数校验、路由分发、SSE 包装 | **薄**，逻辑下沉服务层（`chat.py` 是编排层例外） |
| 服务层 | 业务逻辑：Agent、RAG、记忆、GitHub 同步、评测 | 可独立测试，无状态优先 |
| 存储层 | PostgreSQL（结构化 + BM25 关键词）、Milvus（向量） | 向量不进 pgvector |
| 外部 | GitHub REST、LLM API、HuggingFace | 均通过薄客户端封装 |

---

## 3. 核心模块设计

### 3.1 Chat Agent（对话核心）

基于 **LangGraph `StateGraph`** 的 `model_decision ↔ tool_action` 循环：

- LLM 原生工具调用（bind_tools），无手写路由；
- `max_steps=12` 防止死循环；
- **混合 RAG**：循环前 `ContextAssembler` 预检索证据，循环内模型可调用 `rag.search_similar_documents` 改写 query 重检索；
- **有界上下文**：工具观察结果投影进 token 预算，全文封存进 `chat_sessions`。

### 3.2 多 Agent 工作流编排

`WorkflowOrchestrator`（**自研依赖图，非 LangGraph**）：

```
PlannerAgent → 专用 Agent（并行批次）→ ObserverAgent（≤2 次重规划）→ SynthesisAgent
```

- 专用 Agent（issue / pr_review / ci_debug / report / safety）是无状态 `BaseAgent` 子类；
- Observer 发现可修复的发现时触发重规划，最多 2 次。

### 3.3 RAG 管线

**写入**：`extract → chunk（结构化分派）→ embed（契约校验）→ PostgreSQL + Milvus`

**查询**（`retrieve_knowledge`）：

```
embed query → 混合召回（Milvus 向量 + BM25 关键词）
  → 加权融合（0.62 向量 + 0.30 关键词 + 0.08 双命中）
  → 去重（指纹 + Jaccard ≥0.9）
  → 父块配额（每 parent 最多 2 片）
  → 重排（Qwen3-Rerank API，失败降级启发式）
  → 父子块扩展（neighbor_window=1）
  → 分数阈值 → 上下文压缩
  → answer_gate（answer / 证据不足 / 冲突 / 需澄清）
  → LLM 生成（带引用）或抽取式兜底
```

### 3.4 上下文与记忆

四件套，构成「每轮前组装 → 超限压缩 → 每轮后封存 → 候选审批」闭环：

| 组件 | 职责 |
|---|---|
| `ContextAssembler` | 组装仓库/会话 + 压缩边界 + 记忆 + 证据 + 历史，按 token 预算分层 |
| `ProgressiveContextManager` | 压力分档渐进压缩（normal→warning→auto_compact→aggressive→manual_path），插入压缩边界 + rehydration 状态 + 熔断 |
| `SessionSealer` | 先落原始转录，再 LLM 抽取记忆（快照式），失败兜底 |
| `memory_hub` | 候选记忆人工审批（approve → memory_note 入向量库），召回审计 RecallEvent |

记忆工具通过 **独立 MCP stdio 子进程**（`mcp/memory_server.py`）暴露：`search_evidence` / `get_thread_context` / `read_session_events`。

### 3.5 安全草稿

`SafetyAgent` 识别写/出站意图 → 产出 `ActionDraft` 供人工确认。**全系统唯一 GitHub 变更路径就是这条草稿流，无自动写回。**

### 3.6 技能注册表

`SkillRegistry` 从 `app/skills/*/SKILL.md` 加载技能：声明触发条件 + 工具白名单，激活/版本/校验写入 Agent trace。

---

## 4. 关键流程时序

### 4.1 一轮对话（写读闭环）

```mermaid
sequenceDiagram
    participant FE as 前端(SSE)
    participant R as routes/chat.py
    participant P as ProgressiveContextManager
    participant A as ContextAssembler
    participant C as ChatAgent(LangGraph)
    participant M as MCP memory_server
    participant S as SessionSealer
    participant DB as PostgreSQL

    FE->>R: POST /chat(message)
    R->>P: ensure_headroom(压力超标则压缩)
    R->>DB: 落库 user 消息
    R->>A: assemble(记忆+边界+证据+历史)
    A-->>R: system_context + history + evidence
    loop 图循环 ≤12 步
        R->>C: run_stream
        C->>M: 记忆/检索工具调用
        M-->>C: 工具观察结果
        C-->>FE: SSE thought/tool_use/delta
    end
    R->>DB: 落库 assistant 消息
    R->>S: seal(原始转录先落 chat_sessions)
    S->>DB: 抽取记忆 → thread/conversation_memories + candidates
    R-->>FE: SSE final
```

### 4.2 文档入库

```
上传文档 → process_knowledge_document
  → extract（PDF/DOCX/文本，带大小/页数/解压上限）
  → chunk_document（按后缀分派切分）
  → embed（契约校验，批量 64）
  → add_documents（PostgreSQL Document + Milvus）
  → 状态机 parsing → splitting → embedding → completed/failed
```

### 4.3 仓库同步

```
index_repository_documents
  → 查 Issue/PR/WorkflowRun（失败运行）
  → CI 日志 sanitize_ci_log 脱敏
  → 构建 payload → embed → replace_documents
```

---

## 5. 数据模型（核心表）

| 表 | 职责 | 关键关系 |
|---|---|---|
| `repositories` | 仓库 | 一切的根，repo_id 做隔离 |
| `issues` / `pull_requests` / `workflow_runs` | 同步的 GitHub 数据 | 归属 repo |
| `documents` | RAG 文档（含 memory_note） | 进 Milvus 的候选 |
| `chat_messages` / `chat_sessions` | 原始消息流 / 每轮封存快照 | conversation |
| `thread_memories` / `conversation_memories` | 仓库级 / 会话级记忆快照 | 同构，作用域不同 |
| `memory_candidates` | 待审批长期记忆 | pending → approve/reject |
| `evidence_items` | 证据缓存（可重建） | repo |
| `recall_events` / `audit_logs` | 召回 / 操作审计 | 可追溯 |
| `action_drafts` | 安全草稿 | 人工确认 |
| `agent_workflow_runs` / `agent_task_runs` | 工作流执行记录 | 可重放 |
| `eval_runs` | 评测结果 | 回归 |

**无 Alembic**：启动时 `create_all` + 手写幂等 `ALTER TABLE ... ADD COLUMN` 守卫。

---

## 6. 关键技术决策（ADR 摘要）

| 决策 | 理由 |
|---|---|
| **混合检索（向量 + BM25）** | 纯向量对精确关键词（`#123`、错误码、文件名）召回弱，BM25 补齐 |
| **父块扩展放在检索期而非切分期** | 切分期保持干净不重叠，检索期按需补上下文，减少冗余 |
| **嵌入契约（provider/model/dim 三元组）** | 共用一个 Milvus collection 必须同一向量空间，否则检索失效 |
| **LLM 永远是增强** | 摘要/抽取/重排/检索均有无 LLM 兜底，模型故障不阻断 |
| **原始转录永不丢** | 先封存再抽取，压缩只加摘要边界，可逐字找回 |
| **安全草稿（不自动写回）** | 大模型直写仓库风险不可控，人工终审是底线 |
| **CI 日志入库前脱敏** | 日志最易泄密（token/私钥），脱敏是安全前置 |

---

## 7. 部署架构

Docker Compose 组件：

| 组件 | 端口 | 说明 |
|---|---|---|
| PostgreSQL | 5432 | 结构化数据 + BM25（pgvector 扩展存在但未用向量列） |
| Milvus | 19530（gRPC）/ 9091（metrics） | 向量库 |
| etcd | 无宿主端口 | Milvus 元数据 |
| MinIO | 19000（API）/ 9001（console） | Milvus 对象存储（宿主端口避开本地 MinIO） |
| Redis | 可选 profile | 当前代码未使用 |

后端读**仓库根目录**的 `.env`（非 `backend/.env`）。

---

## 8. 扩展性与演进

- **横向扩展**：服务层无状态，Agent 可水平扩展；瓶颈在 LLM 调用与 Milvus 容量。
- **演进方向**：chunk_size 评测化调参 → HTML 提取 / OCR → 语义/命题分块 → 记忆主动遗忘与合并 → 受控"一键执行"（仍需授权）。
- **技术债**：无 Alembic 迁移、pymilvus 版本无上界（需 pin `<3`）、token 成本未入评测。
