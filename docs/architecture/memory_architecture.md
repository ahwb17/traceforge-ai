# DevFlow 记忆系统架构图（详细版）

> 聚焦「记忆 + 上下文 + RAG 检索」的专项详图。核心文件：
> `backend/app/services/chat_memory.py`、`context_compression.py`、`memory_hub.py`、
> `rag/retrieval.py`、`rag/vector_store.py`、`rag/source_policy.py`、`rag/indexing.py`、
> `mcp/memory_server.py`、`services/conversations.py`。
>
> 心智模型：**工作记忆 == LLM 上下文窗口（小/快/易失）；长期记忆 == 外部存储（大/慢/需检索）**。
> 真实实现落成三层：工作记忆、持久化转录、长期记忆。

---

## 1. 三层记忆总览 + 数据流

```mermaid
flowchart TB
    subgraph REQ["每轮对话请求（routes/chat.py 编排）"]
        Chat["ensure_headroom(压缩) → 落 user → rebuild 证据<br/>→ assemble → ChatAgent → 落 assistant → seal"]
    end

    subgraph WM["① 工作记忆 · 每请求重建 · 有 token 预算 · 易失"]
        direction TB
        Assembler["ContextAssembler.assemble"]
        SC["system_context<br/>[Repo][Conversation][Boundary+Rehyd]<br/>[Memory][Digest][Evidence]"]
        HM["history_messages<br/>recent → microcompact → compress"]
        EV["evidence · EvidenceStore.search<br/>Milvus 语义 + 关键词降级"]
        Assembler --> SC
        Assembler --> HM
        Assembler --> EV
    end

    subgraph TX["② 持久化转录 · 永久 · 压缩只改投影不删原文"]
        MsgStore["MessageStore<br/>chat_messages 表"]
        Boundary["Compact Boundary（system 消息）<br/>meta: preserved_ids / rehydration / transcript_ref"]
        MsgStore --- Boundary
    end

    subgraph LT["③ 长期记忆 · 跨会话 · 需检索"]
        Mem["conversation_memories / thread_memories<br/>结构化快照：facts/decisions/tasks/preferences"]
        Sess["chat_sessions<br/>封存 transcript + digest"]
        Cand["memory_candidates<br/>pending → approve → memory_note"]
    end

    subgraph STORES["外部存储"]
        PG[("PostgreSQL")]
        MV[("Milvus 向量库")]
    end

    subgraph MCPT["按需读取（MCP stdio 子进程）"]
        SearchEv["devflow_search_evidence"]
        ThreadCtx["devflow_get_thread_context"]
        ReadSess["devflow_read_session_events"]
    end

    subgraph CTX["上下文管理"]
        PCM["ProgressiveContextManager<br/>normal→warning→auto_compact→aggressive→manual_path"]
        Compaction["压缩 = LLM 摘要 + rehydration + 保真补充"]
        Micro["microcompact：可再生工具结果 → 标记"]
    end

    Chat -->|读| Assembler
    Chat -->|写| Sealer["SessionSealer.seal"]
    Chat --> PCM

    Assembler --> MsgStore
    Assembler --> Mem
    Assembler --> Sess
    EV --> MV
    EV --> PG

    Sealer -->|LLM 快照抽取| Mem
    Sealer -->|封存原始转录| Sess
    Sealer -->|候选捕获| Cand
    Cand -->|人工 approve| MV

    SearchEv --> MV
    SearchEv --> PG
    ThreadCtx --> MsgStore
    ReadSess --> Sess

    PCM --> Compaction
    Compaction --> Boundary
    Micro --> HM

    MsgStore --> PG
    Mem --> PG
    Sess --> PG
    Cand --> PG
```

**三层职责对照**：

| 层 | 载体 | 生命周期 | 读路径 |
|---|---|---|---|
| 工作记忆 | `ContextAssembler` 产物（内存对象） | 每请求重建，用完即弃 | 直接进 LLM prompt |
| 持久化转录 | `chat_messages` | 永久，永不删 | `MessageStore.recent`（活动投影）/ `MessageStore.timeline`（权威历史） |
| 长期记忆 | `conversation/thread_memories` + `chat_sessions` + `documents`(Milvus) | 跨会话 | `EvidenceStore.search` / `MemoryTools` |

---

## 2. 数据模型（记忆相关 ER 图）

```mermaid
erDiagram
    REPOSITORY ||--o{ CONVERSATION : "has"
    REPOSITORY ||--o| THREAD_MEMORY : "repo 级快照(repo_id unique)"
    REPOSITORY ||--o{ DOCUMENT : "indexes RAG"
    REPOSITORY ||--o{ EVIDENCE_ITEM : "每轮 rebuild"

    CONVERSATION ||--o{ CHAT_MESSAGE : "timeline"
    CONVERSATION ||--o{ CHAT_SESSION : "每轮封存"
    CONVERSATION ||--o| CONVERSATION_MEMORY : "会话级快照(conversation_id unique)"
    CONVERSATION ||--o{ RECALL_EVENT : "召回审计"
    CONVERSATION ||--o{ MEMORY_CANDIDATE : "捕获候选"

    CHAT_SESSION ||--o{ MEMORY_CANDIDATE : "session_id 溯源"
    MEMORY_CANDIDATE }o..o| DOCUMENT : "approve→写入 memory_note(无真实外键,存 approved_document_id)"

    CHAT_MESSAGE {
        uuid id PK
        uuid repo_id FK "可空"
        uuid conversation_id FK
        string role "user/assistant/system/tool"
        text content
        string route
        json tool_calls
        json meta "agent_events/compression_stats/model_usage"
    }
    CHAT_SESSION {
        uuid id PK
        uuid conversation_id FK
        uuid user_message_id
        uuid assistant_message_id
        json transcript_json "原文+工具事件+memory_update"
        text digest
        string status "sealing/sealed/sealed_with_warnings"
    }
    CONVERSATION_MEMORY {
        uuid id PK
        uuid conversation_id FK "unique"
        text summary
        json facts / decisions / tasks
        json open_questions / user_preferences / repo_context / citations
        int sessions_incorporated
    }
    THREAD_MEMORY {
        uuid id PK
        uuid repo_id FK "unique"
        "同 ConversationMemory 字段"
    }
    EVIDENCE_ITEM {
        uuid id PK
        uuid repo_id FK
        uuid conversation_id FK
        string source_type "repository/issue/pr/workflow_run/memory/session/agent_run"
        string source_id
        text content
        json meta
    }
    MEMORY_CANDIDATE {
        uuid id PK
        uuid conversation_id FK
        uuid session_id FK
        string kind "decision/fact/task/preference/repo_context"
        string status "pending/approved/rejected"
    }
    RECALL_EVENT {
        uuid id PK
        uuid conversation_id FK
        string tool_name
        string query
        string scope "project/conversation"
        string mode "hybrid/exact_transcript/sealed_transcript"
        json results_json / citations_json
    }
```

> 关键点：`conversation_memory` / `thread_memory` 是**会话内/仓库内**结构化快照，存在 PostgreSQL 里，**不进 Milvus**（见 §7 源策略）。真正的跨会话长期记忆靠 `memory_candidates` 审批后转成 `memory_note` 的 `Document` 才进向量库。

---

## 3. 写入路径（固化 / consolidation）

每轮对话结束由 `SessionSealer.seal`（[chat_memory.py:1068](backend/app/services/chat_memory.py:1068)）驱动：

```mermaid
sequenceDiagram
    participant R as routes/chat.py
    participant S as SessionSealer
    participant L as LLMClient.chat_json
    participant DB as PostgreSQL
    participant MV as Milvus

    R->>S: seal(user_msg, assistant_msg, tool_calls, trace)
    S->>S: fallback_memory_update（正则确定性兜底<br/>决策/任务/偏好/事实/待办）
    S->>L: _build_memory_update<br/>（已有记忆快照 + 本轮记录 → 返回完整快照）
    alt LLM 成功
        L-->>S: 结构化快照（见下方 schema）
    else LLM 失败
        S-->>S: 回落 fallback（不阻塞本轮）
    end
    S->>DB: 先落原始 chat_sessions（transcript_json + digest，status=sealing）
    S->>DB: _update_thread_memory → conversation_memories<br/>（sessions_incorporated += 1，快照覆盖）
    S->>DB: capture_memory_candidates → memory_candidates(pending)<br/>（decision/fact/task/preference/repo_context 五类）
    S->>DB: 更新 chat_sessions.status = sealed
    Note over S,MV: 候选需人工 approve 后<br/>才 add_document("memory_note") 写入 Milvus
```

**记忆快照 schema**（LLM 结构化输出的字段与上限，`structured_memory_from_model`，[context_compression.py:767](backend/app/services/context_compression.py:767)）：

| 字段 | 上限 | 语义 |
|---|---|---|
| summary | 1100 tokens | 当前工作状态 + 下一步 |
| facts | 16 | 持久事实 |
| decisions | 16 | 已定决策 |
| open_questions | 12 | 未决问题 |
| tasks | 16 | 待办任务 |
| user_preferences | 12 | 用户偏好 |
| repo_context | 16 | 仓库上下文 |
| citations | 16 | 引用 |

**降级链**：LLM 快照 → 正则兜底 `fallback_memory_update` → 摘要字段为空时用 digest 兜底。每一步失败都只降级、不抛错，保证原始转录和本轮回答不受影响。

---

## 4. 读取路径

### 4.1 主动拼装（每请求，服务端预取）

`ContextAssembler.assemble`（[chat_memory.py:459](backend/app/services/chat_memory.py:459)）按固定顺序拼出三段，每段按 token 预算裁剪：

```mermaid
flowchart TB
    Q["repo + conversation + current_message"]

    subgraph B["token 预算（default_context_budget）"]
        B1["max_input = max(24000, 模型窗口)"]
        B2["reserved = 3000（响应保留）"]
        B3["system 12% · memory 22% · evidence 34%<br/>recent 22% · tool 10%"]
    end

    subgraph SC["system_context"]
        SC1["[Current Repository] / [Current Conversation]"]
        SC2["[Compaction Boundary] + [Rehydrated Working State]"]
        SC3["[Thread Memory: N sessions]"]
        SC4["[Previous Session Digest]"]
        SC5["[Related Evidence]"]
        SC1 --> SC2 --> SC3 --> SC4 --> SC5
    end

    subgraph HM["history_messages"]
        H1["MessageStore.recent（活动投影，≤30 条）"]
        H2["microcompact（可再生工具结果→标记）"]
        H3["compress_messages（从后往前按预算保留）"]
        H1 --> H2 --> H3
    end

    subgraph EV["evidence"]
        E1["EvidenceStore.search(limit=8)"]
        E2["Milvus 语义检索（不可用则跳过）"]
        E3["EvidenceItem 关键词打分降级"]
        E1 --> E2
        E1 --> E3
    end

    Q --> B
    Q --> SC
    Q --> HM
    Q --> EV
```

**组装顺序**（`assemble` 内部）：stable_system（仓库/会话）→ memory 段（边界 + 结构化记忆 + 上次 digest）→ evidence 段，逐段 `clip_to_token_budget` 后拼接。若拼装后仍超压且未 microcompact，会再触发一次 microcompact 重拼（[chat_memory.py:577](backend/app/services/chat_memory.py:577)）。

### 4.2 按需读取（模型驱动，经 MCP）

`ChatAgent._memory_context_policy`（[chat_agent.py:1090](backend/app/services/agents/chat_agent.py:1090)）先做意图裁决，再决定走哪条工具路径：

```mermaid
flowchart TB
    M["用户问题"] --> P{"_memory_context_policy"}
    P -->|"提到工具名 / 历史证据·决策·项目记忆"| SE["devflow_search_evidence<br/>持久记忆 + 仓库证据"]
    P -->|"刚刚说 / 上一条消息"| DR["direct_recent_history<br/>（不调工具，直接读近期历史）"]
    P -->|"原话·逐字·审计"| TC["devflow_get_thread_context<br/>跨边界完整原文"]
    P -->|"封存会话·跨会话·上次会话"| RS["devflow_read_session_events<br/>封存摘要 + transcript"]

    SE -->|Milvus| MV[("Milvus")]
    SE -->|关键词降级| PG[("PostgreSQL EvidenceItem")]
    TC --> PG
    RS --> PG
```

三个工具都经 MCP stdio 子进程执行（[mcp/memory_server.py:40](backend/app/mcp/memory_server.py:40)），每次调用重新 fork 子进程（[mcp_client.py:23](backend/app/services/mcp_client.py:23)）。

---

## 5. 混合检索管线（RAG 内部阶段）

`EvidenceStore.search` 与 `rag.search_similar_documents` 共用同一套 `search_similar_documents`（[retrieval.py:560](backend/app/services/rag/retrieval.py:560)）。完整管线：

```mermaid
flowchart TB
    Q["query + repo_id + source_type + filters"]

    subgraph RECALL["召回（双路）"]
        V["vector_recall<br/>Milvus COSINE<br/>AUTOINDEX"]
        K["keyword_recall<br/>BM25（K1=1.5, B=0.75）<br/>字段权重：title 4.0 / path 3.0 / symbol 4.5 / labels 2.5 / content 1.0"]
    end

    V --> FUSE
    K --> FUSE
    FUSE["weighted fusion<br/>vector 0.62 + keyword 0.30<br/>+ dual_recall_bonus 0.08<br/>（两路都命中才加）"]

    FUSE --> DEDUP["去重 + 父块聚合<br/>近重复 Jaccard ≥0.9 剔除<br/>每父块最多保留 2 chunk"]
    DEDUP --> EXPAND["父块上下文扩展<br/>（邻接 chunk 窗口 ±1）"]
    EXPAND --> RERANK["rerank_documents<br/>（可选，重排）"]
    RERANK --> COMP["context_compression<br/>query-aware 抽取式<br/>每项 ≤260 tokens"]
    COMP --> OUT["返回候选证据列表<br/>（含 retrieval 溯源 trace）"]

    style FUSE fill:#eef
    style DEDUP fill:#fee
```

**参数细节**（[retrieval.py:19](backend/app/services/rag/retrieval.py:19)）：

| 参数 | 值 | 含义 |
|---|---|---|
| `VECTOR_FUSION_WEIGHT` | 0.62 | 向量分权重 |
| `KEYWORD_FUSION_WEIGHT` | 0.30 | 关键词分权重 |
| `DUAL_RECALL_BONUS` | 0.08 | 双路命中加成 |
| `BM25_K1 / B` | 1.5 / 0.75 | BM25 参数 |
| `NEAR_DUPLICATE_JACCARD` | 0.9 | 近重复阈值 |
| `MAX_CHUNKS_PER_PARENT` | 2 | 每父块最多 chunk 数 |
| `fetch_limit` | `min(max(limit*8, 40), 200)` | 召回候选上限 |

**降级顺序**：Milvus 不可用（`MilvusUnavailableError`）时，`hybrid` 模式自动退化为纯 BM25；`vector` 模式才向上抛错（[retrieval.py:597](backend/app/services/rag/retrieval.py:597)）。

**向量库 schema**（`MilvusVectorStore`，[vector_store.py:84](backend/app/services/rag/vector_store.py:84)）：`pk / repo_id / document_id / source_type / source_id / title / content / metadata_json / embedding`，主键 `pk`，索引 `AUTOINDEX` + `COSINE`。文档的 `source_id` 用 `uuid5(NAMESPACE_URL, f"devflow:{repo_id}:{source_type}:{key}")` 保证跨重建稳定（[vector_store.py:43](backend/app/services/rag/vector_store.py:43)）。

---

## 6. 上下文压缩阶梯（context management）

### 6.1 压力分级与阈值

```mermaid
flowchart LR
    N["normal"] -->|"达到 warning 阈值"| W["warning"]
    W -->|"达到 auto 阈值"| AC["auto_compact"]
    AC -->|"达到 aggressive 阈值"| AG["aggressive"]
    AG -->|"达到 manual 阈值"| MP["manual_path"]
```

阈值由 `_thresholds_for_window`（[context_compression.py:193](backend/app/services/context_compression.py:193)）从 effective window 递减算出：

- `warning = auto_threshold - warning_buffer`
- `auto = window - auto_buffer`
- `aggressive = window - aggressive_buffer`
- `manual = window - manual_buffer`

（buffer 默认：warning 20000 / auto 13000 / aggressive 8000 / manual 3000，[core/config.py:61](backend/app/core/config.py:61)）

### 6.2 三档压缩计划

`_compaction_plan_for_stage`（[chat_memory.py:827](backend/app/services/chat_memory.py:827)），压力越高越激进：

| 阶段 | keep_recent | summary_tokens | 说明 |
|---|---|---|---|
| `auto_compact` | 8（默认） | 1800（默认） | 常规压缩 |
| `aggressive` | 4 | ~1206 | 更少保留、更短摘要 |
| `manual_path` | 2 | ~900 | 极限压缩 |

### 6.3 压缩动作（`_compact`，[chat_memory.py:717](backend/app/services/chat_memory.py:717)）

```mermaid
flowchart TB
    P["压力超标"] --> PLAN["按 stage 选 plan（auto→aggressive→manual 递进尝试）"]
    PLAN --> KEEP["按 keep_recent 保留末尾消息<br/>adjust_keep_start 保证 API 不变量（不孤悬 tool_result）"]
    KEEP --> SUM["LLM 生成摘要（COMPACT_SUMMARY_SYSTEM_PROMPT）"]
    SUM --> PRESERVE["ensure_compaction_summary_preserves_key_facts<br/>正则抽路径/命令/错误行 → 保真补充"]
    PRESERVE --> RH["rehydration 状态抽取<br/>working_files(5)/active_skills(6)/recent_tools(8)"]
    RH --> INSERT["插入 system 消息 Compact Boundary<br/>meta: preserved_ids/rehydration/transcript_ref"]
    INSERT --> CHECK{"压缩后仍超压?"}
    CHECK -->|是| PLAN
    CHECK -->|否| DONE["完成"]
```

**熔断器**：连续失败 ≥ `context_max_compaction_failures`(3) 时 `circuit_breaker_open`，不再尝试压缩（[chat_memory.py:691](backend/app/services/chat_memory.py:691)）。

**microcompact**（[context_compression.py:492](backend/app/services/context_compression.py:492)）：在 warning 阶段先做轻量压缩——把 `COMPACTABLE_TOOL_HINTS`（workspace/RAG/GitHub 等可再生工具）的旧工具结果替换成 `[Old regenerable tool/context result cleared by microcompact]` 标记 + 关键摘录，保留最近 8 条消息。

---

## 7. 源策略（什么进向量库、什么不进）

`source_policy.py`（[source_policy.py:9](backend/app/services/rag/source_policy.py:9)）定义 RAG 入库纪律：

| 类别 | source_type | 检索方式 | 说明 |
|---|---|---|---|
| **进向量库（RAG）** | `issue` / `pull_request` / `workflow_run` / `project_doc` / `knowledge_file` / `memory_note` | `rag`（Milvus 语义） | 可复用的非结构化知识 |
| **不进向量库（DIRECT）** | `project_overview` / `project_manifest` / `team_member` / `weekly_report` / `chat_session` / `conversation_memory` / `thread_memory` | `direct`（结构化查询） | 结构化/实时状态 |

**关键推论**：会话内记忆（`conversation_memory`）和仓库记忆（`thread_memory`）**不进 Milvus**，只在 PostgreSQL 里按 `conversation_id`/`repo_id` 直查。只有 `memory_candidates` 经人工 approve 转成 `memory_note` 后，才作为 RAG 文档入向量库——这是**唯一**的「会话记忆 → 跨会话可检索」通路。

**CI 日志入库**（[indexing.py:9](backend/app/services/rag/indexing.py:9)）：只有 `conclusion=failure` 的 workflow_run 才入库；日志先经 `sanitize_ci_log` 脱敏（私钥/github token/AWS key/JWT/Bearer/`::add-mask::`），再按 `CI_LOG_CHUNK_CHARS=8000` 切块、最多 `CI_LOG_MAX_CHUNKS=6` 块（[indexing.py:10](backend/app/services/rag/indexing.py:10)）。

---

## 8. 分层速览（ASCII）

```
                    ┌──────────────────────────────────────────────────────────┐
                    │              每轮对话请求  POST /chat                     │
                    └─────────────────────────────┬────────────────────────────┘
                                                  ▼
   ┌──────────────────────────────────────────────────────────────────────────────────┐
   │  写读闭环（chat.py 编排）                                                         │
   │  ensure_headroom(压缩) → 落user → rebuild证据 → assemble → ChatAgent → 落assistant │
   │  → SessionSealer.seal → commit                                                   │
   └───────────────┬──────────────────────────────────────┬───────────────────────────┘
                   │ 读·拼装                              │ 写·固化
                   ▼                                     ▼
   ┌───────────────────────────────┐      ┌────────────────────────────────────────────┐
   │ ① 工作记忆 ContextAssembler   │      │ ③ 长期记忆固化 SessionSealer                │
   │   system_context              │      │  LLM 快照抽取 → 结构化记忆                  │
   │   history_messages            │      │   → conversation_memories                  │
   │   evidence (Milvus+BM25融合)  │      │   → memory_candidates(pending)             │
   └───────┬───────────────┬───────┘      │   → chat_sessions(封存 + digest)           │
           │               │              └───────┬──────────────────────┬─────────────┘
           ▼               ▼                      ▼                      ▼
   ┌──────────────┐ ┌──────────────┐   ┌───────────────────┐    ┌─────────────────────┐
   │ ② 持久化转录 │ │ 按需读取      │   │ PostgreSQL         │    │ 人工 approve 后      │
   │ chat_messages│ │ MemoryTools  │   │ memories/sessions/ │    │ memory_note 入 Milvus │
   │ (永不被删)   │ │  via MCP     │   │ candidates/recall  │    │ 向量库               │
   └──────────────┘ └──────┬───────┘   └───────────────────┘    └─────────────────────┘
                           │ devflow_search_evidence   (Milvus 语义 + BM25 融合)
                           │ devflow_get_thread_context (chat_messages 完整原文)
                           │ devflow_read_session_events (chat_sessions 封存摘要)
```

---

## 9. 关键设计约束（图上看不出来的）

1. **压缩边界只改投影、不删原文**：`MessageStore.recent` 返回模型看到的活动投影，`MessageStore.timeline` 是 UI 历史与精确记忆工具的权威读路径，原始转录永不丢。
2. **LLM 永远是增强、不是必须**：记忆抽取、边界摘要、语义检索每条 LLM 路径都有无 LLM 降级（正则抽取 / 抽取式摘要 / BM25 检索）。
3. **记忆进向量库需人工审批**：`memory_candidates` 默认 `pending`，approve 后才 `add_document("memory_note")` 入 Milvus；`conversation_memory`/`thread_memory` 只在本会话/本仓库内直查，不跨会话。
4. **可观测性**：每次召回写 `recall_events`；每轮写 `compression_stats` / `prompt_diagnostics` / `model_usage`，全链路可审计。
5. **嵌入契约**：`provider/model/dimensions` 三元组一致的仓库才能共用一个 Milvus collection（`embedding_contract`），维度不匹配直接拒绝（[vector_store.py:76](backend/app/services/rag/vector_store.py:76)）。
6. **无迁移工具**：启动时 `create_all` + 手写幂等 `ALTER TABLE`（`main.py`），加列沿用该模式。

---

## 10. 端到端流程图

### 10.1 一轮对话主流程

```mermaid
flowchart TB
    Start(["用户消息 POST /chat"]) --> Resolve["解析 repo + ensure_conversation<br/>（无 active 会话则建默认会话）"]

    Resolve --> Headroom{"ProgressiveContextManager<br/>ensure_headroom：token 压力?"}
    Headroom -->|"normal / warning"| AppendUser
    Headroom -->|"超压"| Micro{"microcompact 已够?"}
    Micro -->|是| AppendUser
    Micro -->|否| Compact["三档压缩：LLM 摘要<br/>+ rehydration 抽取 + 保真补充<br/>→ 插入 Compact Boundary"]
    Compact --> AppendUser

    AppendUser["落 user 消息 → chat_messages"] --> Rebuild["EvidenceStore.rebuild_repo<br/>（重建 EvidenceItem 证据表）"]
    Rebuild --> Assemble["ContextAssembler.assemble<br/>拼 system_context + history + evidence"]
    Assemble --> Agent["ChatAgent（LangGraph 循环 ≤12 步）"]

    subgraph Loop["agent 循环"]
        Decision{"model_decision"}
        Tool{"工具类型?"}
        Decision -->|"要调工具"| Tool
        Tool -->|"记忆工具 devflow_*"| MCP["MCP 子进程<br/>search_evidence / get_thread_context / read_session_events"]
        Tool -->|"workspace / RAG / 其他"| Other["workspace / rag / spec agents"]
        MCP --> Observe["tool_result 观察"]
        Other --> Observe
        Observe --> Decision
    end
    Decision -->|"final answer"| AppendAssistant

    AppendAssistant["落 assistant 消息 + AgentRun"] --> Seal["SessionSealer.seal<br/>LLM 抽取 → 更新记忆 → 捕获候选 → 封存"]
    Seal --> Commit(["commit → 返回 SSE final（含 compression_stats）"])
```

### 10.2 记忆生命周期（产生 → 长期化 → 检索）

```mermaid
flowchart TB
    Turn["一轮对话结束"] --> Extract["LLM 快照抽取<br/>（失败则正则 fallback_memory_update）"]
    Extract --> ConvMem["conversation_memories<br/>（会话内直查，不进 Milvus）"]
    Extract --> Cand["memory_candidates<br/>（status=pending）"]

    Cand --> Review{"人工 review"}
    Review -->|approve| Doc["add_document('memory_note')<br/>写入 PostgreSQL + Milvus"]
    Review -->|reject| Rej["status=rejected（丢弃）"]

    Doc --> Retrievable["跨会话可检索<br/>devflow_search_evidence / rag.search_similar_documents"]
    ConvMem --> SameConv["仅同会话复用<br/>（ContextAssembler 直查）"]
```

### 10.3 记忆检索降级流程（一次 search 的决策）

```mermaid
flowchart TB
    Q["query"] --> Hybrid{"retrieval_method"}
    Hybrid -->|hybrid| Dual["双路召回：Milvus 语义 + BM25"]
    Hybrid -->|vector| V["仅 Milvus"]
    Hybrid -->|fulltext| K["仅 BM25"]

    Dual --> MilvusOK{"Milvus 可用?"}
    MilvusOK -->|是| Fuse["加权融合 0.62/0.30 + 0.08 加成"]
    MilvusOK -->|否（MilvusUnavailableError）| Fallback["降级为纯 BM25"]

    Fuse --> Post["去重 + 父块聚合 + 扩展 + rerank + 压缩"]
    Fallback --> Post
    V -->|"不可用则抛错"| Err["vector-only 才向上抛"]
    K --> Post
    Post --> Out(["候选证据列表"])
```
