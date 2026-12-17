# DevFlow AI API 接口文档

> 版本：v1.0 ｜ 更新日期：2026-10-28 ｜ Base URL：`http://localhost:8000`

---

## 0. 概述

- **协议**：HTTP/JSON；聊天与部分分析接口支持 **SSE 流式**（`/stream` 结尾）。
- **认证**：前后端内部直连，无独立鉴权；GitHub 访问通过 `.env` 中的 `GITHUB_TOKEN`（PAT，Bearer 直连）完成，**无 OAuth**。
- **数据隔离**：绝大多数接口以 `repo_id`（仓库 UUID）为作用域，跨仓库数据不互通。
- **约定**：路径参数 `{repo_id}` / `{issue_id}` / `{pr_id}` / `{run_id}` 均为 UUID；列表接口通常支持分页参数。

---

## 1. 仓库与同步（Repos / Conversations / Workspaces）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/repos/connect` | 连接 GitHub 仓库 |
| GET | `/api/repos` | 仓库列表 |
| POST | `/api/repos/{repo_id}/sync` | 触发仓库数据同步（Issue/PR/CI） |
| POST | `/api/repos/{repo_id}/select` | 选中/激活仓库 |
| DELETE | `/api/repos/{repo_id}` | 删除仓库及其数据 |
| GET | `/api/repos/{repo_id}/sync-status` | 同步状态 |
| GET | `/api/repos/{repo_id}/conversations` | 会话列表 |
| POST | `/api/repos/{repo_id}/conversations` | 创建会话 |
| DELETE | `/api/repos/{repo_id}/conversations/{conversation_id}` | 删除会话 |
| POST | `/api/workspaces` | 创建工作区 |
| GET | `/api/workspaces` | 工作区列表 |
| POST | `/api/workspaces/multi-repo-report` | 多仓库汇总报告 |

---

## 2. 智能对话（Chat）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/chat` | 单轮对话（同步返回 `ChatResponse`） |
| POST | `/api/chat/stream` | 单轮对话（SSE 流式，推荐） |
| GET | `/api/chat/history` | 会话历史消息 |
| GET | `/api/chat/workflow-runs` | 工作流运行记录 |
| POST | `/api/chat/plan` | 生成执行计划（WorkflowSpec） |
| POST | `/api/chat/plan/execute/stream` | 执行计划（流式） |
| POST | `/api/chat/recommendations` | 推荐提问（prompt suggestions） |

### 请求体 `ChatRequest`

```json
{
  "repo_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
  "conversation_id": null,
  "message": "这个仓库的认证逻辑最近改了什么？",
  "context": {}
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `repo_id` | ✅ | 目标仓库 UUID |
| `conversation_id` | ❌ | 会话 UUID；为空时自动创建/复用会话 |
| `message` | ✅ | 用户本轮输入 |
| `context` | ❌ | 客户端附加上下文（检索过滤 `label/path/state/start_date/end_date`、`source_type`、`limit`、`team_members` 等） |

### 响应 `ChatResponse`

```json
{
  "run_id": "...", "message_id": "...", "route": "chat",
  "answer": "...", "citations": [{"type":"issue","id":"...","title":"..."}],
  "tool_calls": [], "agent_events": [],
  "completion": {}, "compression_stats": {}, "progressive_compaction": {},
  "model_usage": [], "context_diagnostics": {}
}
```

---

## 3. Issue / PR / CI 分析

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/repos/{repo_id}/issues` | Issue 列表 |
| GET | `/api/issues/{issue_id}` | Issue 详情 |
| POST | `/api/issues/{issue_id}/analyze` | Issue 分析（分类/根因） |
| POST | `/api/issues/{issue_id}/analyze/stream` | Issue 分析（流式） |
| GET | `/api/issues/{issue_id}/similar` | 相似 Issue |
| GET | `/api/repos/{repo_id}/pull-requests` | PR 列表 |
| GET | `/api/pull-requests/{pr_id}` | PR 详情 |
| POST | `/api/pull-requests/{pr_id}/analyze` | PR 评审 |
| POST | `/api/pull-requests/{pr_id}/analyze/stream` | PR 评审（流式） |
| POST | `/api/pull-requests/{pr_id}/snapshot` | PR 快照 |
| POST | `/api/pull-requests/{pr_id}/worktree` | 创建 PR 工作树 |
| POST | `/api/pull-requests/{pr_id}/review-checklist` | 生成评审清单 |
| POST | `/api/repos/{repo_id}/pr-snapshots/cleanup` | 清理 PR 快照 |
| GET | `/api/repos/{repo_id}/workflow-runs` | CI 运行列表 |
| GET | `/api/workflow-runs/{run_id}` | CI 运行详情 |
| GET | `/api/workflow-runs/{run_id}/failed-jobs` | 失败 job |
| POST | `/api/workflow-runs/{run_id}/analyze` | CI 排障分析 |
| POST | `/api/workflow-runs/{run_id}/analyze/stream` | CI 排障（流式） |

---

## 4. RAG 知识库

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/rag/models` | 可用模型目录（embedding/rerank） |
| GET | `/api/rag/repositories` | 知识库列表 |
| GET | `/api/rag/repositories/{repo_id}` | 知识库详情 |
| PATCH | `/api/rag/repositories/{repo_id}/config` | 更新知识库配置（top_k/rerank/threshold/chunk） |
| GET | `/api/rag/repositories/{repo_id}/documents` | 文档列表 |
| POST | `/api/rag/repositories/{repo_id}/documents` | 上传文档（202 异步处理） |
| GET | `/api/rag/repositories/{repo_id}/documents/{document_id}/chunks` | 文档切分片段 |
| POST | `/api/rag/repositories/{repo_id}/documents/{document_id}/retry` | 重试失败文档 |
| DELETE | `/api/rag/repositories/{repo_id}/documents/{document_id}` | 删除文档 |
| POST | `/api/rag/repositories/{repo_id}/retrieval-tests` | 检索测试 |
| GET | `/api/rag/repositories/{repo_id}/retrieval-tests` | 检索测试历史 |
| GET | `/api/rag/{repo_id}/status` | RAG 状态（文档/嵌入/向量库） |
| POST | `/api/rag/{repo_id}/search` | 检索（返回候选证据） |
| POST | `/api/rag/{repo_id}/ask` | 检索 + 生成回答（带引用） |
| POST | `/api/rag/{repo_id}/reindex` | 重建索引 |

### `POST /api/rag/{repo_id}/ask` 请求/响应要点

请求：`{"question": "...", "top_k": 5, "source_types": [...], "metadata_filters": {...}}`

响应：`{"answer": "...[1][2]...", "sources": [...], "generation_mode": "llm|extractive", "retrieval_config": {...}}`——`generation_mode` 为 `extractive` 表示 LLM 不可用时的抽取式兜底。

---

## 5. 记忆与知识（Knowledge / Memory）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/repos/{repo_id}/knowledge` | 知识条目列表 |
| GET | `/api/repos/{repo_id}/memory/search` | 搜索持久记忆 |
| GET | `/api/repos/{repo_id}/memory/recall-events` | 记忆召回审计 |
| GET | `/api/repos/{repo_id}/memory/status` | 记忆状态（索引/文档/候选/召回计数） |
| GET | `/api/repos/{repo_id}/memory/candidates` | 待审批记忆候选 |
| POST | `/api/repos/{repo_id}/memory/candidates/{candidate_id}/approve` | **批准候选记忆**（写入向量库） |
| POST | `/api/repos/{repo_id}/memory/candidates/{candidate_id}/reject` | 拒绝候选记忆 |
| POST | `/api/repos/{repo_id}/knowledge/notes` | 创建知识笔记 |
| POST | `/api/repos/{repo_id}/knowledge/upload` | 上传知识文件 |
| GET | `/api/repos/{repo_id}/knowledge/graph` | 知识图谱 |
| POST | `/api/repos/{repo_id}/knowledge/graph/rebuild` | 重建知识图谱 |
| DELETE | `/api/repos/{repo_id}/knowledge/{source_id}` | 删除知识条目 |
| GET/POST/DELETE | `/api/repos/{repo_id}/team-members` | 团队成员管理 |

---

## 6. 安全草稿（Action Drafts）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/action-drafts` | 创建写操作草稿 |
| GET | `/api/action-drafts` | 草稿列表 |
| GET | `/api/action-drafts/audit-logs` | 审计日志 |
| GET | `/api/action-drafts/{draft_id}` | 草稿详情 |
| POST | `/api/action-drafts/{draft_id}/cancel` | 取消草稿 |
| POST | `/api/action-drafts/{draft_id}/confirm` | **确认草稿**（唯一写回入口） |

---

## 7. 评测（Evaluations）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/evals/suites` | 评测集列表 |
| POST | `/api/evals/run` | 运行 Agent 评测 |
| POST | `/api/evals/rag/run` | 运行 RAG 质量评测（Ragas + 本地指标） |
| POST | `/api/evals/{eval_id}/rescore` | 重评分（不重跑 Agent） |
| GET | `/api/evals/compare` | 评测对比 |
| POST | `/api/evals/{eval_id}/issue-draft` | 生成 Issue 草稿（从评测诊断） |
| GET | `/api/evals` | 评测记录列表 |
| GET | `/api/evals/{eval_id}` | 评测详情 |

---

## 8. 其他（Reports / Search / Skills / Code Graph / Feedback / Project Index / Webhooks）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/reports/weekly` | 周报 |
| POST | `/api/reports/repo-health` | 仓库健康度 |
| POST | `/api/search` | 全局搜索 |
| GET | `/api/skills` | 技能列表 |
| GET | `/api/skills/mcp-status` | MCP 运行时状态 |
| GET | `/api/skills/{skill_name}` | 技能详情 |
| POST | `/api/repos/{repo_id}/code-graph/rebuild` | 重建代码图谱 |
| GET | `/api/repos/{repo_id}/code-symbols` | 代码符号 |
| GET | `/api/repos/{repo_id}/code-graph/search` | 代码图谱搜索 |
| GET | `/api/chat/feedback/metrics` | 反馈指标 |
| GET | `/api/chat/feedback/trace/{run_id}` | 运行 trace |
| GET/POST | `/api/chat/feedback` | 反馈列表/创建 |
| PATCH | `/api/chat/feedback/{feedback_id}` | 更新反馈 |
| GET | `/api/repos/{repo_id}/memory-index/state` | 项目索引状态 |
| POST | `/api/repos/{repo_id}/memory-index/scan` | 触发项目扫描 |
| POST | `/api/repos/{repo_id}/memory-index/snooze` | 暂停扫描 |
| POST | `/api/webhooks/github` | GitHub webhook 入口 |

---

## 9. SSE 流式事件

流式接口（`/stream` 结尾）按事件推送，典型事件序列：

```
thought → tool_use → tool_result → delta ... → final
```

`final` 事件携带完整 `ChatResponse`（含 `answer`、`citations`、`compression_stats`、`context_diagnostics`）。

---

## 10. 错误约定

- 404：资源不存在（如 `_repo_or_404`）
- 422：请求体校验失败（Pydantic）
- 409/400：业务冲突（如候选已审批、评测集缺少来源）
- 评测/RAG 不可用时降级而非报错（返回 `partial` / `insufficient_evidence` 等状态）
