# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

DevFlow AI is a full-stack AI agent for GitHub PR/Issue collaboration. It syncs GitHub data (issues, PRs + files + review comments, workflow runs + logs), analyzes it through LLM agents, serves a RAG knowledge base over that data, and returns structured advice plus **safety drafts** — in the current state it never writes back to GitHub directly.

Stack: FastAPI + SQLAlchemy 2.0 + PostgreSQL (pgvector image) + Milvus on the backend; Next.js 15 (App Router) + React 19 + React Query + Tailwind on the frontend; LangChain/LangGraph for the agent loop; an OpenAI-compatible LLM (default DeepSeek `deepseek-v4-pro`).

## Commands

Run from the repo root unless noted. The backend reads `.env` from the **repo root**, not `backend/`.

### Infrastructure (Docker)
```bash
docker compose up -d postgres etcd minio milvus
```
Host ports: PostgreSQL `5432`, Milvus gRPC `19530` (+ metrics `9091`), MinIO `19000` (API) / `9001` (console). etcd has no host port. Redis is an optional profile and unused by the code. `scripts/init_pgvector.sql` creates the `vector` extension.

### Backend
```bash
cd backend
python -m venv .venv          # MUST use Python 3.12 or 3.13 — pinned deps have no 3.14 wheels
.venv/Scripts/python.exe -m pip install -r requirements.txt
# optional: local embeddings (pulls torch)
.venv/Scripts/python.exe -m pip install -r requirements-local-embedding.txt
.venv/Scripts/python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```
Tests run from `backend/` (test modules do `from app...`):
```bash
.venv/Scripts/python.exe -m pytest                              # all
.venv/Scripts/python.exe -m pytest app/tests/test_chunking.py   # one file
.venv/Scripts/python.exe -m pytest app/tests/test_chunking.py::test_chunk_text_keeps_paragraphs_and_respects_size_limit
```
Most tests are pure unit tests; those touching `repos`, `sync`, or `vector_store` expect a live PostgreSQL/Milvus.

### Frontend
```bash
cd frontend
npm install
npm run dev        # http://localhost:3000
npm run build
npm run lint
```

## Configuration

`.env` sits at the repo root and is read by `backend/app/core/config.py` (`env_file=("../.env", ".env")`). Copy `.env.example` and fill `LLM_API_KEY` (DeepSeek) and `GITHUB_TOKEN` (a personal access token used directly against the REST API — there is no OAuth flow; `app/services/github/client.py` sends it as `Bearer`).

Embedding defaults to `qwen_local` (`Qwen/Qwen3-Embedding-0.6B`, 1024 dims). Providers are normalized in `app/services/rag/embeddings.py`. The provider/model/dimensions form an **embedding contract**: every repository sharing one Milvus collection must use the same triple, enforced at embed time. Local embedding needs `requirements-local-embedding.txt` and downloads the model from HuggingFace on first use.

## Architecture

### Request flow
Next.js pages under `frontend/app/*/page.tsx` call the backend through `frontend/lib/api.ts`. FastAPI routes are thin (`backend/app/api/routes/`, ~20 routers wired in `backend/app/main.py`); the logic lives in `backend/app/services/`.

### Chat agent (the core)
`backend/app/services/agents/chat_agent.py` drives the conversation as a LangGraph `StateGraph` (`model_decision` ↔ `tool_action`) with the LLM doing native tool-calling. Two properties matter:

- **Hybrid RAG**: `ContextAssembler` (in `app/services/chat_memory.py`) pre-retrieves evidence before the loop; inside the loop the model can also call `rag.search_similar_documents` to rewrite the query and re-search.
- **Bounded context**: tool observations are projected into a token budget for the next model call, while the full transcript is sealed into `chat_sessions`. See `app/services/context_compression.py`.

Per-conversation tools are assembled in `chat.py`'s `_build_conversation_tools`; memory tools go through an MCP stdio client (`app/services/mcp_client.py`).

### Multi-agent workflow
`app/services/agents/workflow_orchestrator.py` runs `PlannerAgent → specialized agents → ObserverAgent → SynthesisAgent` as a dependency graph, with parallel batches and up to 2 replans when the observer flags fixable findings. Specialized agents (`issue_agent`, `pr_review_agent`, `ci_debug_agent`, `report_agent`, `safety_agent`, …) are stateless `BaseAgent` subclasses in `app/services/agents/`.

### RAG and data provenance
The RAG pipeline (`app/services/rag/`) is chunking → embedding → hybrid retrieval → rerank → answer. Vectors live in **Milvus**, not pgvector (the pgvector image/extension is present, but `db/models.py` uses no vector columns).

A core design rule from the README: RAG returns **candidate evidence only**. Current source code comes from the workspace tools / local checkout; team members and live Issue/PR/CI state come from structured DB queries. Only reusable unstructured knowledge (Issue/PR text, CI logs, uploaded docs, approved long-term memory) goes into the vector store.

### Safety / writes
`SafetyAgent` classifies write/outbound intent and produces an `ActionDraft` for human confirmation. The only GitHub-mutation path is that draft flow; nothing writes to GitHub automatically.

### Data model & migrations
`backend/app/db/models.py` defines ~30 tables (repositories, issues, pull_requests + files + review comments, workflow_runs, conversations, chat_messages/sessions, thread/conversation memories, action_drafts, audit_logs, agent workflow/task runs, eval_runs, …).

There is **no Alembic setup** despite `alembic` being a dependency: `backend/app/main.py`'s startup does `Base.metadata.create_all` plus hand-written idempotent `ALTER TABLE ... ADD COLUMN` guards. When adding a column, follow that pattern (`if "<col>" not in columns`).

### Skill registry
`app/services/skills/registry.py` loads `SKILL.md` files from `backend/app/skills/*/`. Skills activate on explicit request or trigger conditions and declare an allowed tool set (explicit skills enforce it); activation, version, and validation are written into the agent trace.

## Gotchas

- `requirements.txt` pins 2024-era versions → use Python 3.12/3.13, not 3.14.
- `pymilvus>=2.5.0` has no upper bound and resolves to 3.x at install time. It works for basic status/delete calls but the code was written against 2.x — pin `pymilvus<3` if Milvus calls fail at runtime.
- `.env` belongs at the repo root; the backend will not find it in `backend/.env`.
- On Windows with a **non-ASCII username**, `next dev` crashes with `EXDEV` writing its config cache under `%APPDATA%\nextjs-nodejs`. Work around by redirecting APPDATA and disabling telemetry:
  ```bash
  NEXT_TELEMETRY_DISABLED=1 APPDATA="<repo>/.appdata" npm run dev
  ```
- `docker-compose.yml` remaps MinIO's host API port to `19000` (from `9000`) to avoid colliding with an unrelated local MinIO. Milvus reaches MinIO over the internal Docker network, so this host mapping only affects human access.
