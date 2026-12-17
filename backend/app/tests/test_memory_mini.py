from app.memory_mini import (
    AgentMemory,
    ExtractiveSummarizer,
    LongTermMemory,
    WorkingMemory,
    estimate_tokens,
    extract_memories,
)


def test_token_estimation_is_positive_and_language_aware() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("数据库存储") >= 4  # four CJK chars ~4 tokens
    assert estimate_tokens("hello world of code") >= 3  # three ascii words


def test_working_memory_overflows_and_compacts_keeping_recent() -> None:
    wm = WorkingMemory(max_tokens=50, keep_recent=2)
    summarizer = ExtractiveSummarizer(max_tokens=100)
    for index in range(6):
        wm.add("user", f"这是第 {index} 条很长很长很长很长很长很长的消息")

    assert wm.is_overflow()
    summary = wm.compact(summarizer)

    assert summary is not None
    assert wm.messages[0].role == "system"
    assert len(wm.messages) == 3  # 1 summary + 2 kept recent


def test_working_memory_does_not_compact_below_keep_recent() -> None:
    wm = WorkingMemory(max_tokens=10, keep_recent=4)
    wm.add("user", "hello")
    assert wm.compact(ExtractiveSummarizer()) is None


def test_long_term_memory_retrieves_relevant_items_first() -> None:
    memory = LongTermMemory()
    memory.add("PostgreSQL 存储结构化数据", kind="fact", importance=0.5)
    memory.add("前端使用 Next.js", kind="fact", importance=0.5)

    results = memory.retrieve("数据库用什么", k=1)

    assert results[0].content == "PostgreSQL 存储结构化数据"


def test_long_term_memory_scores_by_importance_and_recency() -> None:
    memory = LongTermMemory()
    low = memory.add("无关紧要的内容", kind="fact", importance=0.1)
    memory.add("关键决定：使用 PostgreSQL", kind="decision", importance=0.9)
    memory.tick()
    high_accessed = memory.retrieve("PostgreSQL", k=1)[0]

    assert high_accessed.content == "关键决定：使用 PostgreSQL"
    assert high_accessed.importance > low.importance


def test_long_term_memory_evicts_low_value_items() -> None:
    memory = LongTermMemory(max_items=2)
    memory.add("first", importance=0.1)
    memory.add("second", importance=0.9)
    memory.add("third", importance=0.5)

    assert len(memory) == 2
    remaining = {item.content for item in memory.retrieve("", k=10)}
    assert "first" not in remaining  # the lowest-importance item was evicted


def test_extract_memories_classifies_decisions_and_tasks() -> None:
    memories = extract_memories("我们决定使用 PostgreSQL。接下来需要部署 Milvus。")

    kinds = {kind for _content, kind, _importance in memories}
    assert "decision" in kinds
    assert "task" in kinds


def test_end_to_end_compacts_and_recalls_across_turns() -> None:
    memory = AgentMemory(working_max_tokens=60, keep_recent=4)
    turns = [
        ("我们决定用 PostgreSQL 存储结构化数据。", "已记录：数据库使用 PostgreSQL。"),
        ("向量检索用 Milvus，需要单独部署。", "明白，Milvus 是向量库。"),
        ("前端框架改为 Next.js 15。", "记录：前端采用 Next.js 15。"),
        ("认证使用 Bearer Token。", "已记录认证逻辑。"),
    ]
    for user, assistant in turns:
        memory.remember_turn(user, assistant)

    assert memory.compaction_count >= 1
    context = memory.context_for("数据库用什么")
    assert "PostgreSQL" in context
    assert memory.stats()["long_term_items"] >= 1


def test_compaction_restores_rehydration_state() -> None:
    wm = WorkingMemory(max_tokens=50, keep_recent=2)
    for index in range(6):
        wm.add("user", f"我们决定用 PostgreSQL 存储结构化数据，这是第 {index} 条很长很长的消息")

    wm.compact(ExtractiveSummarizer())

    assert wm.messages[0].role == "system"
    assert "[Rehydrated Working State]" in wm.messages[0].content
    assert "决策" in wm.messages[0].content
    assert wm.rehydration_count >= 1


def test_long_term_memory_dedupes_similar_items() -> None:
    memory = LongTermMemory()
    memory.add("使用 PostgreSQL 存储结构化数据", kind="fact")
    memory.add("使用 PostgreSQL 存储数据", kind="fact")  # 近重复，少了"结构化"

    assert len(memory) == 1
    assert memory.merge_count == 1


def test_long_term_memory_forgets_stale_items() -> None:
    memory = LongTermMemory()
    memory.add("很久以前的旧事实", kind="fact", importance=0.3)
    for _ in range(100):
        memory.tick()  # 让它的 recency 彻底衰减

    removed = memory.forget_stale(min_value=0.2)

    assert len(memory) == 0
    assert len(removed) == 1


def test_agent_memory_accepts_pluggable_summarizer() -> None:
    class FixedSummarizer:
        def summarize(self, texts, max_tokens=None):
            return "固定摘要"

    memory = AgentMemory(working_max_tokens=20, keep_recent=2, summarizer=FixedSummarizer())
    for index in range(6):
        memory.remember_turn(f"消息 {index}", "回复")

    assert memory.compaction_count >= 1
    assert any("固定摘要" in message.content for message in memory.working.messages)
