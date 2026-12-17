# DevFlow AI 架构图

> 基于 2026-10 代码状态整理，与 README 中的简版架构图互补，本图补充了请求流、记忆系统、RAG 管线和安全机制的内部结构。

## 总体架构

```mermaid
flowchart TB
    subgraph FE["前端 · Next.js 15 + React 19 + React Query"]
        direction LR
        Pages["页面路由<br/>chat / issues / pull-requests / ci<br/>knowledge / rag / action-drafts / reports ..."]
        ApiClient["lib/api.ts<br/>统一 API 客户端"]
        Pages --> ApiClient
    end

    subgraph ROUTES["FastAPI 路由层 · ~18 个薄路由"]
        ChatRoute["chat.py（例外：编排层）<br/>SSE 流式 · 每轮调用<br/>压缩→落库→组装→Agent→封存"]
        OtherRoutes["repos / issues / pull_requests / ci<br/>rag / knowledge / skills<br/>action_drafts / evaluations / ..."]
    end

    subgraph SVC["服务层 backend/app/services"]
        direction TB
        subgraph AGENT["Agent 层"]
            ChatAgent["ChatAgent<br/>LangGraph 三节点循环<br/>model_decision ⇄ tool_action<br/>max_steps=12"]
            Orchestrator["WorkflowOrchestrator（自研依赖图，非 LangGraph）<br/>Planner → 专用Agent(并行批) → Observer(≤2次重规划) → Synthesis"]
            SpecAgents["专用 Agent（无状态 BaseAgent 子类）<br/>issue / pr_review / ci_debug / report<br/>recommendation / safety / github_retrieval"]
            SkillReg["SkillRegistry<br/>加载 app/skills/*/SKILL.md<br/>触发条件 + 工具白名单"]
            ChatAgent --> Orchestrator
            Orchestrator --> SpecAgents
            ChatAgent -.激活.-> SkillReg
        end

        subgraph MEM["记忆与上下文层（chat_memory.py）"]
            PCM["ProgressiveContextManager<br/>token 压力检测 · 压缩边界（摘要+rehydration）<br/>三档递进 · 熔断器"]
            Assembler["ContextAssembler<br/>预组装 [Repo][Boundary]<br/>[Thread Memory][Digest][Evidence]"]
            Evidence["EvidenceStore<br/>混合检索：Milvus → 关键词降级<br/>EvidenceItem 可重建缓存"]
            Sealer["SessionSealer<br/>先落原始转录 → LLM 快照式记忆抽取<br/>→ ThreadMemory/ConversationMemory → 候选捕获"]
            MemoryHub["memory_hub<br/>候选审批：approve → memory_note 入向量库<br/>RecallEvent 审计"]
            PCM --> Assembler
            Assembler --> Evidence
            Sealer --> MemoryHub
        end

        subgraph RAG["RAG 层 rag/"]
            direction LR
            Chunking["chunking"] --> Embedding["embeddings<br/>Qwen3-Embedding-0.6B<br/>(provider/model/dim 契约)"] --> VectorStore["vector_store<br/>Milvus"] --> Retrieval["retrieval<br/>混合检索"] --> Rerank["rerank"] --> QA["qa"]
            Policy["source_policy<br/>入库纪律：只存候选证据"]
            Policy -.约束.-> VectorStore
        end

        GithubSvc["github/ · client + repos_sync<br/>PAT Bearer · 同步 Issue/PR/Review评论/WorkflowRun+日志"]
        LLM["llm/client · OpenAI 兼容<br/>chat_json 结构化输出"]
        Compression["context_compression<br/>token 估算 · 预算裁剪 · microcompact"]
    end

    subgraph STORES["存储"]
        PG[("PostgreSQL（pgvector 镜像）<br/>~30 张表：repos/issues/PR/CI/<br/>chat_messages/sessions/<br/>thread+conversation_memories/<br/>memory_candidates/evidence_items/<br/>recall_events/action_drafts ...")]
        Milvus[("Milvus<br/>RAG 文档 + memory_note<br/>（etcd + MinIO 为其依赖）")]
    end

    subgraph EXT["外部"]
        GHAPI["GitHub REST API"]
        LLMAPI["LLM API（默认 DeepSeek）"]
        HF["HuggingFace<br/>本地 embedding 模型下载"]
    end

    MCP["MCP memory_server（stdio 子进程）<br/>手写 JSON-RPC<br/>search_evidence / get_thread_context / read_session_events"]

    ApiClient --> ChatRoute
    ApiClient --> OtherRoutes
    ChatRoute --> PCM
    ChatRoute --> Assembler
    ChatRoute --> ChatAgent
    ChatRoute --> Sealer

    ChatAgent -->|bind_tools 原生工具调用| LLM
    ChatAgent -->|记忆工具| MCP
    MCP --> Evidence
    ChatAgent --> RAG
    ChatAgent --> SpecAgents

    Assembler --> Compression
    Sealer --> LLM
    Sealer --> PG
    MemoryHub --> Milvus
    Evidence --> Milvus
    Evidence --> PG
    Retrieval --> Milvus
    RAG --> PG
    GithubSvc --> PG
    GithubSvc --> GHAPI
    LLM --> LLMAPI
    Embedding --> HF
    SpecAgents --> GithubSvc
    OtherRoutes --> PG
    OtherRoutes --> RAG
```

## 一轮对话的请求流（写读闭环）

```mermaid
sequenceDiagram
    participant FE as 前端 (SSE)
    participant R as routes/chat.py
    participant C as ContextAssembler
    participant A as ChatAgent (LangGraph)
    participant M as MCP memory_server
    participant S as SessionSealer
    participant DB as PostgreSQL
    participant MV as Milvus

    FE->>R: POST /chat (message)
    R->>R: ProgressiveContextManager.ensure_headroom<br/>(压力超标则插入压缩边界)
    R->>DB: chat_messages 落库 user 消息
    R->>R: EvidenceStore.rebuild_repo (证据缓存重建)
    R->>C: assemble(记忆+边界+证据 → token 预算内上下文)
    C-->>R: system_context + history + evidence

    loop 图循环 ≤12 步
        R->>A: run_stream
        A->>A: model_decision (LLM 决策)
        A->>M: 工具调用 (如 devflow_search_evidence)
        M->>MV: 向量检索
        M->>DB: 关键词降级检索 / 审计 RecallEvent
        M-->>A: 工具观察结果
        A-->>FE: SSE: thought / tool_use / tool_result / delta
    end
    A-->>R: final answer + tool_calls + trace

    R->>DB: chat_messages 落库 assistant 消息
    R->>S: seal(原始转录先落 chat_sessions)
    S->>DB: LLM 抽取记忆 → thread/conversation_memories
    S->>DB: 捕获 memory_candidates (pending)
    Note over S,MV: 候选经人工 approve 后<br/>才作为 memory_note 进入 Milvus
    R-->>FE: SSE: final (含 compression_stats)
```

## 分层速览

```
┌─────────────────────────────────────────────────────────────┐
│ 前端  Next.js 15 · React 19 · React Query · Tailwind          │
│       app/*/page.tsx ──> lib/api.ts                           │
└──────────────────────────┬──────────────────────────────────┘
                           │ HTTP / SSE
┌──────────────────────────▼──────────────────────────────────┐
│ 路由  FastAPI ~18 routers（薄；chat.py 例外，为编排层）      │
└──────────────────────────┬──────────────────────────────────┘
┌──────────────────────────▼──────────────────────────────────┐
│ 服务层                                                      │
│  Agent：ChatAgent(LangGraph) · WorkflowOrchestrator · Skills  │
│  记忆：Assembler · Sealer · EvidenceStore · memory_hub       │
│  RAG：chunk→embed→vector→retrieve→rerank→qa (+source_policy) │
│  其他：github 同步 · llm · context_compression · evals      │
└───────┬─────────────────┬──────────────────┬───────────────┘
        │                 │                  │
   ┌────▼────┐      ┌────▼────┐        ┌────▼─────────┐
   │Postgres │      │ Milvus  │        │ GitHub REST   │
   │~30 张表 │      │ 向量库  │        │ + LLM API     │
   └─────────┘      └─────────┘        └────────────────┘
   （旁路：MCP stdio 子进程提供记忆工具，独立进程独立会话）
```

## 关键设计约束（图上看不出来的）

1. **RAG 只存候选证据**：当前代码走工作区工具、团队与实时状态走结构化查询，只有 Issue/PR 文本、失败 CI 日志、文档、批准的长期记忆进向量库（`source_policy` 强制）。
2. **安全草稿模式**：`SafetyAgent` 识别写意图后只产出 `ActionDraft` 供人确认，全系统没有自动写 GitHub 的路径；记忆进向量库同样需要人工 approve。
3. **嵌入契约**：provider/model/dimensions 三元组一致的仓库才能共用一个 Milvus collection。
4. **无迁移工具**：启动时 `create_all` + 手写幂化 ALTER TABLE（main.py）。
5. **LLM 永远是增强**：记忆抽取、边界摘要、证据检索每条 LLM 路径都有无 LLM 降级，原始转录永不丢。
