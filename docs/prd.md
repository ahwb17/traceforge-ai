# DevFlow AI 产品需求文档（PRD）

> 版本：v1.0 ｜ 状态：已实现（回填文档） ｜ 更新日期：2026-10-28

---

## 1. 产品概述

**DevFlow AI** 是一个面向 GitHub 协作的全栈 AI Agent，围绕 PR / Issue / CI 三件事工作：把仓库的 GitHub 数据同步进来，通过多 Agent 与 RAG 知识库分析，最终输出**结构化的评审意见、CI 排障结论、项目报告**，并在需要写回时生成**安全草稿供人工确认**。

**一句话定位**：GitHub 团队的 AI 协作副驾驶——把散落在 Issue / PR / CI 里的知识收敛成一个可问答、可记忆、可评测的知识系统。

**核心价值主张**：

1. **省时间**：把 PR review、CI 排障、Issue 分类这些重复劳动交给 Agent，人只做终审。
2. **有上下文**：跨会话记忆 + RAG，Agent 记得这个仓库之前发生过什么。
3. **可控安全**：系统从不自动写回 GitHub，所有写操作都先出草稿等人工确认。
4. **可验证**：内置 Ragas + 本地检索指标评测，效果可量化、可回归。

---

## 2. 目标用户与场景

### 2.1 用户画像

| 画像 | 特征 | 核心诉求 |
|---|---|---|
| **软件工程师**（主） | 每天要 review PR、跟进 Issue、排查失败 CI | 快速拿到评审意见和排障线索 |
| **Tech Lead / 架构师** | 跨多个仓库关注项目健康度 | 项目概览、周报、趋势 |
| **团队管理者** | 关心进度与风险 | 可核对的结论与引用来源 |

### 2.2 典型场景

- **S1 代码评审**：开发提交 PR → Agent 读取 PR 的 diff + 文件 + 评审评论 → 输出关键变更、风险点、需关注文件。
- **S2 CI 排障**：CI 失败 → Agent 读取 workflow run 日志（已脱敏）→ 定位首个错误、根因、修复建议。
- **S3 Issue 分类**：新 Issue 进来 → Agent 自动分类（bug / feature / documentation / ops）。
- **S4 知识问答**：工程师问"这个仓库的认证逻辑怎么改的？" → 混合检索从历史 Issue/PR/文档里召回证据并作答，逐条标引用。
- **S5 写操作走草稿**：Agent 想提 PR 评论 → 只产出 ActionDraft，人工确认后手动执行。
- **S6 跨会话持续工作**：昨天排查的问题，今天继续问，Agent 记得上下文和决策。

---

## 3. 问题与目标

### 3.1 核心痛点

1. GitHub 数据（Issue/PR/CI 日志）分散且难检索，历史决策沉没在关闭的 Issue 里。
2. 长对话的上下文窗口有限，多轮后 Agent 会"忘事"。
3. 大模型直接写仓库风险高，团队不敢放权给自动化。

### 3.2 产品目标

- **T1 检索质量**：证据召回命中率（recall@k）和排序质量（MRR）达到可用水平。
- **T2 回答可信**：回答忠实于检索证据（faithfulness），可逐条核对引用。
- **T3 上下文可控**：长对话下上下文压缩不丢关键事实，成本可控。
- **T4 安全兜底**：任何写回 GitHub 的动作都必须经过人工确认。

---

## 4. 核心功能需求

### 4.1 GitHub 数据同步

- **FR-1.1** 同步 Issue（标题、正文、labels、state、作者、时间）。
- **FR-1.2** 同步 PR（标题、正文、文件列表、review comments、分支、merge 状态）。
- **FR-1.3** 同步 Workflow Run 及其日志，**仅同步失败运行**。
- **FR-1.4** CI 日志入库前强制脱敏：私钥、`ghp_`/`gho_` token、AWS AKIA、JWT、`Authorization: Bearer`、API key 等一律替换为 `[REDACTED_*]`。
- **FR-1.5** 认证方式：Personal Access Token（PAT）通过 REST API 直连（无 OAuth 流程）。

### 4.2 智能对话（Chat Agent）

- **FR-2.1** 基于 LangGraph 的决策循环（`model_decision ↔ tool_action`），LLM 原生工具调用。
- **FR-2.2** SSE 流式输出：thought / tool_use / tool_result / delta 逐事件推送。
- **FR-2.3** 预检索 + 循环内重检索：进入循环前先组装证据，循环内模型可改写 query 重新检索。
- **FR-2.4** 有界上下文：工具观察结果按 token 预算裁剪进下一轮，全文封存进 chat_sessions。

### 4.3 多 Agent 工作流

- **FR-3.1** 编排：`PlannerAgent → 专用 Agent（并行批次）→ ObserverAgent → SynthesisAgent` 依赖图。
- **FR-3.2** Observer 发现可修复问题时可**最多重规划 2 次**。
- **FR-3.3** 专用 Agent：issue / pr_review / ci_debug / report / safety / recommendation 等，均为无状态。

### 4.4 RAG 知识库

- **FR-4.1** 切分：按文件类型分派——Markdown（标题/代码块/分页）、JSON（顶层字段）、CSV（按行+表头）、代码（AST/正则符号）、纯文本（段落→句子→硬切）。
- **FR-4.2** 检索：混合召回（Milvus 向量 + PostgreSQL BM25 关键词）→ 加权融合 → 去重 → 重排 → 父子块扩展。
- **FR-4.3** 重排：优先 Qwen3-Rerank API，失败降级本地启发式。
- **FR-4.4** 回答：优先 LLM 生成（带 `[1][2]` 引用），失败降级抽取式回答。
- **FR-4.5** 门禁（answer_gate）：判定 `answer / 证据不足 / 冲突 / 需澄清`，证据不足时不硬答。

### 4.5 上下文与记忆

- **FR-5.1** 每轮前组装上下文：仓库/会话 + 压缩边界 + 结构化记忆 + 证据 + 近期历史，按 token 预算分层。
- **FR-5.2** 渐进式压缩：压力分档（normal → warning → auto_compact → aggressive → manual_path），逐档尝试直到压力回落。
- **FR-5.3** 状态恢复（rehydration）：压缩前抽取决策/待办/关键主题，压缩后恢复，避免摘要丢关键事实。
- **FR-5.4** 每轮封存（SessionSealer）：先落原始转录，再 LLM 抽取记忆，失败不影响对话完成。
- **FR-5.5** 两级记忆：`ThreadMemory`（仓库级）+ `ConversationMemory`（会话级）。
- **FR-5.6** 长期记忆**人工审批**：抽取的决策/事实/偏好先进候选队列，人工 approve 后才作为 `memory_note` 进向量库。

### 4.6 安全草稿（SafetyDraft）

- **FR-6.1** SafetyAgent 识别写/出站意图并分类风险。
- **FR-6.2** 只产出 `ActionDraft` 供人工确认，**全系统无自动写回 GitHub 的路径**。
- **FR-6.3** 关键操作记录审计日志（audit_logs / recall_events）。

### 4.7 技能注册表

- **FR-7.1** 从 `SKILL.md` 文件加载技能，声明触发条件与工具白名单。
- **FR-7.2** 显式技能强制其允许的工具集；激活/版本/校验写入 Agent trace。

### 4.8 评测系统

- **FR-8.1** Ragas 语义指标：faithfulness、context_precision/recall、answer_relevancy、agent_goal_accuracy、tool_call_accuracy/F1。
- **FR-8.2** 本地检索指标：recall@k、precision@k、MRR、NDCG。
- **FR-8.3** 固定回归评测集（JSON）+ 自动冒烟测试。
- **FR-8.4** 逐题诊断：按失败模式（召回不足 / 噪声 / 忠实度 / 相关性）给出修复建议。

---

## 5. 非功能需求

| 类别 | 需求 |
|---|---|
| **性能** | SSE 流式响应；检索候选上限保护；父块每 chunk 最多召回 2 片；CI 日志切片（8000 字符/块、最多 6 块）；文档切分上限 5000 块 |
| **安全** | PAT 认证；CI 日志脱敏；写操作人工确认；记忆召回审计；仓库级数据隔离 |
| **可观测性** | 检索 pipeline trace（每阶段输入/输出计数）；上下文压缩 stats；压缩边界审计；评测诊断 |
| **可维护性** | 后端薄路由 + 服务层；嵌入契约校验（provider/model/dimensions）；降级链完整（LLM/重排/摘要/检索均有兜底） |
| **合规** | 敏感数据不入向量库；日志脱敏后再入库 |

---

## 6. 关键设计原则（约束）

1. **RAG 只存候选证据**：当前代码与实时状态走结构化查询，只有 Issue/PR 文本、CI 日志、文档、批准的长期记忆进向量库（source_policy 强制）。
2. **安全草稿模式**：全系统唯一的 GitHub 变更路径是 ActionDraft → 人工确认，绝不自动写。
3. **嵌入契约**：provider/model/dimensions 三元组一致的仓库才能共用一个 Milvus collection。
4. **LLM 永远是增强**：摘要、记忆抽取、检索、重排每条 LLM 路径都有无 LLM 降级，原始转录永不丢。
5. **原始转录永不丢**：先封存再抽取，压缩只加摘要边界不删原文，可通过 `get_thread_context` 逐字找回。

---

## 7. 范围边界（Out of Scope，当前版本）

- ❌ 不自动写回 GitHub（只有草稿，无自动合并/评论/关 Issue）。
- ❌ 无 OAuth 授权流（PAT 直连）。
- ❌ 无数据库迁移工具（启动时 create_all + 幂等 ALTER，非 Alembic）。
- ❌ 无语义分块、命题分块（只有结构化 + 递归切分）。
- ❌ 无 OCR（PDF 走 pypdf 文本层，扫描件会得到空文本）。
- ❌ token 成本未纳入评测指标（已测延迟，未测成本）。
- ❌ 无多租户 SaaS 化的计费/配额体系。

---

## 8. 成功指标

| 维度 | 指标 |
|---|---|
| 检索 | recall@k、precision@k、MRR、NDCG |
| 生成 | faithfulness、answer_relevancy |
| Agent | agent_goal_accuracy、tool_call_accuracy/F1、Issue 分类准确率、PR 关键文件覆盖率、CI 失败检测 |
| 上下文 | 压缩比、压缩次数、rehydration 成功、上下文压力分级 |
| 安全 | 写操作草稿率 100%、敏感信息泄露 0 次 |

---

## 9. 里程碑建议（后续演进）

| 阶段 | 目标 |
|---|---|
| **M1 巩固检索** | 用评测套件对 chunk_size 做网格搜索，把切分参数从"惯例"变成"实测"；补 token 成本与冗余率指标 |
| **M2 补齐输入** | HTML 提取、扫描 PDF 接 OCR |
| **M3 记忆进阶** | 记忆候选审批流产品化、主动遗忘、记忆合并去重 |
| **M4 高级分块** | 语义分块 / 命题分块（在评测证明现有切分召回不足后再上） |
| **M5 自动化闭环** | 在安全草稿基础上增加受控的"一键执行"（仍需显式授权） |
