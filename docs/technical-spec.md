# DevFlow AI 技术规范

> 版本：v1.0 ｜ 更新日期：2026-10-28
> 定位：工程实现标准——编码、数据、错误处理、安全、可观测性、测试、配置、部署。
> 配套：`docs/prd.md`（需求）、`docs/architecture/architecture_design.md`（设计）、`docs/api.md`（接口）

---

## 1. 技术栈与版本约束

| 项 | 规范 |
|---|---|
| 语言 | Python **3.12 / 3.13**（**禁止 3.14**：依赖 pin 在 2024 版，无 3.14 wheel） |
| 后端 | FastAPI + SQLAlchemy **2.0**（`Mapped[]` / `mapped_column` 风格） |
| 前端 | Next.js 15（App Router）+ React 19 + React Query + Tailwind |
| 向量库 | Milvus，**依赖必须 `pymilvus<3`**（代码按 2.x 编写，3.x 部分调用会失败） |
| LLM | OpenAI 兼容接口，默认 DeepSeek `deepseek-v4-pro` |
| Embedding | 默认 `Qwen/Qwen3-Embedding-0.6B`（1024 维） |

---

## 2. 编码规范

### 2.1 分层

- **路由层薄**：`api/routes/*` 只做参数校验、路由分发、SSE 包装；业务逻辑下沉 `services/*`。
- 例外：`routes/chat.py` 是编排层（组装上下文/工具/Agent），允许承载编排逻辑。
- Agent 子类**无状态**（`BaseAgent` 子类，`run()` 纯函数式，依赖注入）。

### 2.2 类型与风格

- 每个模块顶部 `from __future__ import annotations`。
- 全量类型标注：`Mapped[...]`、`dataclass`、`list[str]`、`X | None`。
- 公开类/函数必须有 docstring，说明意图与约束（尤其**约束**——如"不可变""调用方负责回滚"）。
- 命名：模块小写下划线；类 PascalCase；常量全大写；私有用 `_` 前缀。

### 2.3 数据访问

- SQLAlchemy 2.0 声明式：`Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)`。
- 列表/字典字段用 `JSON` 列（`Mapped[list[str]] = mapped_column(JSON, default=list)`）。
- 所有时间字段 `DateTime(timezone=True)`。

---

## 3. 数据模型规范

### 3.1 主键与作用域

- 主键一律 **UUID**（`uuid.uuid4` 默认）。
- 数据隔离靠 `repo_id` 外键（`ForeignKey("repositories.id")`），查询必须带 `_repo_filter` / `_conversation_filter` 作用域过滤。

### 3.2 迁移（关键约束）

- **无 Alembic**：启动时 `Base.metadata.create_all` + 手写幂等 `ALTER TABLE ... ADD COLUMN`。
- 新增列必须按此模式，且带存在性守卫：

```python
# 新增列前检查，避免重复迁移报错
if "<col>" not in [c["name"] for c in inspect(conn).get_columns("<table>")]:
    op.execute("ALTER TABLE <table> ADD COLUMN <col> ...")
```

### 3.3 嵌入契约（硬约束）

- provider / model / dimensions **三元组一致**的仓库才能共用同一 Milvus collection，`validate_embedding_contract` 强制校验，不一致直接拒绝（不截断、不补零）。

---

## 4. 接口契约规范

### 4.1 Schema

- 请求/响应用 Pydantic `BaseModel`，集中在 `app/schemas/`。
- 路径/主键参数用 `UUID` 类型；可选字段显式 `= None`；默认值用 `Field(default_factory=...)`（勿用可变默认）。
- 路由声明 `response_model=`，保证响应 schema 一致。

### 4.2 状态码

| 场景 | 状态码 |
|---|---|
| 异步处理（文档上传/扫描） | `202` |
| 资源不存在 | `404`（`_repo_or_404` 等） |
| 请求体校验失败 | `422`（Pydantic 自动） |
| 业务冲突（已审批/缺来源） | `400` / `409` |
| 降级（LLM/Ragas 不可用） | 不报错，返回 `partial` / `insufficient_evidence` 状态 |

### 4.3 流式（SSE）

- `/stream` 接口按事件推送：`thought → tool_use → tool_result → delta ... → final`。
- `final` 事件必须携带完整 `ChatResponse`（answer/citations/compression_stats/context_diagnostics）。

---

## 5. 错误处理与降级规范

**核心原则：LLM 永远是增强，不是依赖。** 每条 LLM 路径都必须有无 LLM 兜底：

| 路径 | 主实现 | 降级 |
|---|---|---|
| 记忆抽取 | LLM 快照 | `fallback_memory_update`（关键词启发式） |
| 上下文摘要 | LLM 摘要 | `fallback_compaction_summary` |
| RAG 回答 | LLM 生成 | `extractive_answer`（抽取式） |
| 重排 | Qwen3-Rerank API | 本地启发式 `rerank_documents` |
| 向量召回 | Milvus | 关键词 BM25（Milvus 不可用时） |
| 评测打分 | Ragas judge | 跳过语义分，仅硬规则+本地指标 |

其他规范：

- **压缩熔断**：连续压缩失败 ≥ 阈值则停止尝试（`_consecutive_failures`）。
- **封存容错**：`SessionSealer` 先落原始转录再抽取，抽取失败不影响对话完成，只标记 `sealed_with_warnings`。

---

## 6. 安全规范

1. **无自动写回**：全系统唯一 GitHub 变更路径是 `ActionDraft → 人工 confirm`。
2. **敏感数据脱敏**：CI 日志入库前经 `sanitize_ci_log`，替换私钥/`ghp_` token/AWS AKIA/JWT/Bearer/API key 为 `[REDACTED_*]`。
3. **密钥管理**：密钥只从 `.env` 读取（`settings`），**禁止硬编码**。
4. **记忆人审**：长期记忆候选必须 `approve` 后才作为 `memory_note` 入向量库。
5. **召回审计**：记忆召回写 `RecallEvent`（查询/结果/来源/模式），可追溯。
6. **数据隔离**：RAG 只存候选证据（`source_policy`），当前代码/实时状态走结构化查询。

---

## 7. 可观测性规范

| 机制 | 内容 |
|---|---|
| 检索 `pipeline_trace` | 每阶段（召回/融合/去重/重排/父块/阈值/压缩/门禁）输入/输出计数 |
| `compression_stats` | token 预算分解、压力分级、history_coverage、microcompact 统计 |
| `context_diagnostics` | 组装上下文的逐项 token 估算 |
| `model_usage` | 每轮 LLM 调用用量 |
| `recall_events` | 记忆召回审计 |
| `audit_logs` | 写操作审计 |

**约定**：关键流程（检索、压缩、封存、写操作）必须产出结构化 trace，禁止裸 `print`；异常必须带上下文（堆栈 + 触发输入 + 阶段）。

---

## 8. 测试规范

- 测试目录 `app/tests/`，模块 `from app...` 导入。
- 命名：`test_<模块>.py`，函数 `test_<行为>`。
- 纯逻辑用**单元测试**（无外部依赖）；涉及 `repos` / `sync` / `vector_store` 的测试需 live PostgreSQL/Milvus。
- 关键不变量必须覆盖：token 预算不超限、切分无数据丢失、稳定 ID 可复现、降级路径可用、原始转录不丢。
- 运行：`cd backend && .venv/Scripts/python.exe -m pytest`（或指定文件/单测）。

---

## 9. 配置规范

- `.env` 位于**仓库根目录**（`config.py` 用 `env_file=("../.env", ".env")`），**不是** `backend/.env`。
- 必需：`LLM_API_KEY`（DeepSeek）、`GITHUB_TOKEN`（PAT，Bearer 直连）。
- 可选：`requirements-local-embedding.txt`（本地 embedding，会拉 torch + HuggingFace 模型）。
- Embedding provider/model/dimensions 变更会触发**契约破坏**，必须同步所有共用该 collection 的仓库。

---

## 10. 部署运行规范

| 组件 | 端口 | 说明 |
|---|---|---|
| PostgreSQL | 5432 | 结构化 + BM25 |
| Milvus | 19530（gRPC）/ 9091（metrics） | 向量 |
| etcd | 无宿主端口 | Milvus 元数据 |
| MinIO | 19000（API）/ 9001（console） | Milvus 对象存储（宿主端口避开本地 MinIO） |
| Redis | 可选 profile | 当前代码未使用 |

- 后端：`.venv/Scripts/python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload`。
- 前端：`npm run dev`（Windows 非 ASCII 用户名需重定向 APPDATA 并关 telemetry）。
- `scripts/init_pgvector.sql` 创建 `vector` 扩展。

---

## 附：已知技术债（需在改动时逐步清偿）

1. 无 Alembic 迁移（依赖手写 `ALTER TABLE` 守卫）。
2. `pymilvus` 无上界（需 pin `<3`）。
3. token 成本未纳入评测指标（已测延迟）。
4. 无语义/命题分块（仅结构化 + 递归）。
5. 无 OCR（PDF 走 pypdf 文本层）。
