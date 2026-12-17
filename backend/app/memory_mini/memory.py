"""一个零依赖、最小的 Agent 记忆系统。

这是 DevFlow 项目（``chat_memory.py`` / ``context_compression.py`` /
``memory_hub.py``）记忆概念的**教学实现**，把核心心智模型浓缩如下：

    工作记忆（working memory）  == LLM 上下文窗口（小、快、易失）
    长期记忆（long-term memory） == 外部存储（大、慢、需要检索）

系统由四个动作驱动，分别对应下面的类：

    写（consolidation）  -> extract_memories + AgentMemory.remember_turn
    读（retrieval）      -> LongTermMemory.retrieve
    压（compaction）     -> WorkingMemory.compact + ExtractiveSummarizer
    忘（eviction）       -> LongTermMemory.forget / forget_stale

除这四个动作外，还补上了真实系统里几个关键机制：

    * 状态恢复（rehydration）——压缩前抽取决策/待办/关键主题，压缩后恢复，
      避免摘要丢关键事实；
    * 记忆去重（dedup）——写入相似记忆时合并，而不是重复堆积；
    * 主动遗忘（forget_stale）——按长期价值主动清理，而非只在满时被动淘汰。

没有任何第三方依赖：token 计数是启发式，检索用关键词重叠代替 embedding，
摘要用抽取式代替 LLM 调用。这三处都是可以换成真实实现的**接缝**
（tokenizer、embedding、LLM 摘要器），其中摘要器已经做成可插拔的
``Summarizer`` 接口。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_WORD_RE = re.compile(r"[a-z0-9_\-]{2,}", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?])|\n+")

# 用关键词猜测哪些句子值得记住。这里是故意做得很粗糙的启发式；真实系统会用
# LLM 抽取结构化的事实 / 决策 / 任务 / 偏好（对照 SessionSealer._build_memory_update）。
_DECISION_MARKERS = ("决定", "decided", "decide", "确定", "采用", "选择", "改为")
_FACT_MARKERS = ("是", "使用", "用", "存储", "部署", "is", "use", "using", "store", "deploy")
_TASK_MARKERS = ("需要", "待办", "接下来", "todo", "next", "要", "must", "should", "need")


def estimate_tokens(text: str) -> int:
    """粗略估算 token 数：CJK 字符约 1 token/字，ASCII 约 4 字符/token。"""

    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    ascii_chars = sum(1 for char in text if char.isascii() and not char.isspace())
    return cjk + max(1, ascii_chars // 4)


def _keywords(text: str) -> list[str]:
    """抽取 ASCII 单词、CJK 整段和 CJK 二元组，用于重叠度打分。"""

    lowered = (text or "").lower()
    tokens = _WORD_RE.findall(lowered)
    for segment in _CJK_RE.findall(lowered):
        tokens.append(segment)
        tokens.extend(segment[index : index + 2] for index in range(max(0, len(segment) - 1)))
    return tokens


def _split_sentences(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_SPLIT_RE.split(text) if part.strip()]


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _char_bigrams(text: str) -> set[str]:
    """字符二元组，用于中文近重复检测（比关键词 Jaccard 更鲁棒）。"""

    compact = re.sub(r"\s+", "", (text or "").lower())
    return {compact[index : index + 2] for index in range(max(0, len(compact) - 1))}


def _char_overlap(left: set[str], right: set[str]) -> float:
    """字符二元组的重叠系数：交集 / 较短集合大小。"""

    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


@dataclass
class Message:
    role: str
    content: str


@dataclass
class MemoryItem:
    """长期记忆里的一条记录。

    ``importance`` 在写入时赋值（真实系统会从本轮对话里估算）；
    ``created_at`` / ``last_accessed`` 是单调时钟的刻度，用于 recency 打分；
    ``access_count`` 记录它被召回过的次数。
    """

    content: str
    kind: str = "fact"
    importance: float = 0.5
    created_at: int = 0
    last_accessed: int = 0
    access_count: int = 0
    id: int = 0


class Summarizer(Protocol):
    """摘要器的可插拔接口。默认实现是抽取式，真实系统可传入 LLM 实现。"""

    def summarize(self, texts: list[str], max_tokens: int | None = None) -> str: ...


class ExtractiveSummarizer:
    """零依赖的摘要器：保留显著性最高的句子。

    真实系统会用 LLM 调用替换它、并保留这个作为兜底（对照
    ``fallback_compaction_summary``）。句子按"关键词在全文出现频率"打分，
    这样高频主题会留下、一次性的填充句会被丢弃。
    """

    def __init__(self, max_tokens: int = 300) -> None:
        self.max_tokens = max_tokens

    def summarize(self, texts: list[str], max_tokens: int | None = None) -> str:
        budget = max_tokens or self.max_tokens
        sentences: list[str] = []
        seen: set[str] = set()
        for text in texts:
            for sentence in _split_sentences(text):
                normalized = " ".join(sentence.split())
                if not normalized or normalized in seen:
                    continue
                # 丢弃元数据标记（如 "[Summaries of 3 earlier messages]"），
                # 避免它被当成正文反复摘要。
                if normalized.startswith("[") and normalized.endswith("]"):
                    continue
                seen.add(normalized)
                sentences.append(normalized)
        if not sentences:
            return ""

        frequencies: dict[str, int] = {}
        for sentence in sentences:
            for keyword in set(_keywords(sentence)):
                frequencies[keyword] = frequencies.get(keyword, 0) + 1

        def salience(sentence: str) -> float:
            keywords = _keywords(sentence)
            if not keywords:
                return 0.0
            return sum(frequencies.get(keyword, 0) for keyword in keywords) / len(keywords)

        ranked = sorted(sentences, key=salience, reverse=True)
        selected: list[str] = []
        used = 0
        for sentence in ranked:
            if used + estimate_tokens(sentence) > budget:
                break
            selected.append(sentence)
            used += estimate_tokens(sentence)
        return " ".join(selected)


def extract_working_state(texts: list[str]) -> dict[str, list[str]]:
    """压缩前抽取"工作状态"，压缩后恢复（rehydration）。

    只保留结构化的事实——决策、待办、关键主题——而不是整段原文，这样即使摘要
    丢失了细节，Agent 仍能记得"现在在做什么、还欠什么"。对照项目的
    ``ProgressiveContextManager._rehydration_state``。
    """

    decisions: list[str] = []
    tasks: list[str] = []
    frequencies: dict[str, int] = {}
    for text in texts:
        for sentence in _split_sentences(text):
            lowered = sentence.lower()
            if any(marker in lowered for marker in _DECISION_MARKERS):
                decisions.append(sentence)
            if any(marker in lowered for marker in _TASK_MARKERS):
                tasks.append(sentence)
            for keyword in _keywords(sentence):
                frequencies[keyword] = frequencies.get(keyword, 0) + 1
    key_terms = [kw for kw, _ in sorted(frequencies.items(), key=lambda pair: pair[1], reverse=True) if len(kw) > 1][:5]
    return {"decisions": decisions, "tasks": tasks, "key_terms": key_terms}


def render_working_state(state: dict[str, list[str]]) -> str:
    lines: list[str] = []
    if state.get("decisions"):
        lines.append("决策：" + "；".join(state["decisions"][:5]))
    if state.get("tasks"):
        lines.append("待办：" + "；".join(state["tasks"][:5]))
    if state.get("key_terms"):
        lines.append("关键主题：" + "、".join(state["key_terms"]))
    return "\n".join(lines)


class WorkingMemory:
    """上下文窗口：一个有界消息列表，会溢出、会压缩。"""

    def __init__(self, max_tokens: int = 4000, keep_recent: int = 4) -> None:
        self.messages: list[Message] = []
        self.max_tokens = max_tokens
        self.keep_recent = keep_recent
        self.rehydration_count = 0
        self._state: dict[str, list[str]] = {"decisions": [], "tasks": [], "key_terms": []}

    def add(self, role: str, content: str) -> None:
        self.messages.append(Message(role, content))

    def tokens(self) -> int:
        return sum(estimate_tokens(message.role) + estimate_tokens(message.content) for message in self.messages)

    def is_overflow(self) -> bool:
        return self.tokens() > self.max_tokens

    def compact(self, summarizer: Summarizer) -> str | None:
        """把最近 ``keep_recent`` 条以外的所有消息摘要掉，并恢复工作状态。

        压缩前用 ``extract_working_state`` 抽出决策/待办/关键主题，压缩后作为
        ``[Rehydrated Working State]`` 放回窗口，再附上摘要。返回摘要文本；
        没有可压缩内容时返回 ``None``。
        """

        if len(self.messages) <= self.keep_recent:
            return None
        to_summarize = self.messages[: -self.keep_recent]
        recent = self.messages[-self.keep_recent :]
        # 只从原始 user/assistant 消息抽状态和摘要，跳过系统边界消息，
        # 否则上次的状态/摘要文本会被当成原始内容重新抽取，导致状态叠加。
        raw = [message.content for message in to_summarize if message.role in {"user", "assistant"}]
        self._merge_state(extract_working_state(raw))
        summary = summarizer.summarize(raw)

        rebuilt: list[Message] = []
        state_text = render_working_state(self._state)
        if state_text:
            rebuilt.append(Message("system", f"[Rehydrated Working State]\n{state_text}"))
            self.rehydration_count += 1
        if summary:
            rebuilt.append(Message("system", f"[Summaries of {len(to_summarize)} earlier messages]\n{summary}"))
        self.messages = rebuilt + recent
        return summary

    def _merge_state(self, incoming: dict[str, list[str]]) -> None:
        """把新抽取的状态合并进累积状态，去重并限制长度。

        决策和待办是持久的承诺，需要累积；关键主题反映最新内容，直接覆盖。
        """

        for key in ("decisions", "tasks"):
            seen = set(self._state[key])
            for value in incoming.get(key, []):
                if value not in seen:
                    self._state[key].append(value)
                    seen.add(value)
            self._state[key] = self._state[key][-10:]
        self._state["key_terms"] = incoming.get("key_terms", [])


class LongTermMemory:
    """带检索打分、去重和淘汰机制的外部记忆。

    检索按 recency、relevance、importance 三者的加权融合排序——这正是
    Generative Agents 论文以及 DevFlow 证据检索使用的三元组。
    """

    RECENCY_WEIGHT = 0.35
    RELEVANCE_WEIGHT = 0.40
    IMPORTANCE_WEIGHT = 0.25
    RECENCY_HALF_LIFE = 20  # 多少刻度后 recency 衰减到一半
    DEDUP_SIMILARITY = 0.6  # 关键词 Jaccard 超过此值视为同一条记忆

    def __init__(self, max_items: int = 1000) -> None:
        self.max_items = max_items
        self.merge_count = 0
        self._items: dict[int, MemoryItem] = {}
        self._next_id = 1
        self._clock = 0

    def add(self, content: str, kind: str = "fact", importance: float = 0.5) -> MemoryItem:
        existing = self._find_similar(content, kind)
        if existing is not None:
            # 相似记忆合并：取更高的重要性、刷新访问时间，而不是重复堆积。
            existing.importance = max(existing.importance, importance)
            existing.last_accessed = self._clock
            self.merge_count += 1
            return existing
        item = MemoryItem(
            content=content,
            kind=kind,
            importance=max(0.0, min(1.0, importance)),
            created_at=self._clock,
            last_accessed=self._clock,
            id=self._next_id,
        )
        self._next_id += 1
        self._items[item.id] = item
        self._evict_if_needed()
        return item

    def retrieve(self, query: str, k: int = 5) -> list[MemoryItem]:
        if not self._items:
            return []
        query_keywords = set(_keywords(query))
        scored = sorted(self._items.values(), key=lambda item: self._score(query_keywords, item), reverse=True)
        selected = scored[: max(1, k)]
        for item in selected:
            item.last_accessed = self._clock
            item.access_count += 1
        return selected

    def tick(self) -> None:
        self._clock += 1

    def forget(self, keep: int | None = None) -> list[MemoryItem]:
        """把条目数量降到 ``keep``（默认 ``max_items``），优先淘汰得分最低的。"""

        target = self.max_items if keep is None else keep
        overflow = len(self._items) - target
        if overflow <= 0:
            return []
        ranked = sorted(self._items.values(), key=lambda item: self._score(set(), item))
        removed = ranked[:overflow]
        for item in removed:
            del self._items[item.id]
        return removed

    def forget_stale(self, min_value: float = 0.2) -> list[MemoryItem]:
        """主动遗忘：移除长期价值（recency + importance）低于阈值的条目。

        和 ``forget`` 不同，这是按价值主动清理，而不是等到超过容量才被动淘汰。
        """

        removed = [item for item in self._items.values() if self._value(item) < min_value]
        for item in removed:
            del self._items[item.id]
        return removed

    def _find_similar(self, content: str, kind: str) -> MemoryItem | None:
        bigrams = _char_bigrams(content)
        if not bigrams:
            return None
        best: MemoryItem | None = None
        best_score = self.DEDUP_SIMILARITY
        for item in self._items.values():
            if item.kind != kind:
                continue
            score = _char_overlap(bigrams, _char_bigrams(item.content))
            if score > best_score:
                best, best_score = item, score
        return best

    def _value(self, item: MemoryItem) -> float:
        recency = 0.5 ** (max(0, self._clock - item.last_accessed) / self.RECENCY_HALF_LIFE)
        return self.RECENCY_WEIGHT * recency + self.IMPORTANCE_WEIGHT * item.importance

    def _score(self, query_keywords: set[str], item: MemoryItem) -> float:
        relevance = _jaccard(query_keywords, set(_keywords(item.content))) if query_keywords else 0.0
        return self._value(item) + self.RELEVANCE_WEIGHT * relevance

    def _evict_if_needed(self) -> None:
        self.forget(keep=self.max_items)

    def __len__(self) -> int:
        return len(self._items)


def extract_memories(text: str) -> list[tuple[str, str, float]]:
    """启发式固化：从一轮回复里抽出 ``(content, kind, importance)``。

    替代真实系统里的 LLM 快照。句子按关键词提示分类，importance 是粗略猜测。
    这里故意是有损的——它只是演示"写"这条路径，不是生产级实现。
    """

    memories: list[tuple[str, str, float]] = []
    for sentence in _split_sentences(text):
        lowered = sentence.lower()
        if any(marker in lowered for marker in _DECISION_MARKERS):
            memories.append((sentence, "decision", 0.8))
        elif any(marker in lowered for marker in _TASK_MARKERS):
            memories.append((sentence, "task", 0.6))
        elif any(marker in lowered for marker in _FACT_MARKERS):
            memories.append((sentence, "fact", 0.5))
    return memories


class AgentMemory:
    """把工作记忆 + 长期记忆编排成 write/read/compress 的循环。"""

    def __init__(
        self,
        working_max_tokens: int = 4000,
        keep_recent: int = 4,
        long_term_max_items: int = 1000,
        summarizer: Summarizer | None = None,
    ) -> None:
        self.working = WorkingMemory(working_max_tokens, keep_recent)
        self.long_term = LongTermMemory(long_term_max_items)
        self.summarizer = summarizer or ExtractiveSummarizer()
        self.compaction_count = 0

    def remember_turn(self, user_input: str, agent_response: str) -> None:
        """记录一轮 user/assistant 对话，窗口溢出时触发压缩。"""

        self.long_term.tick()
        self.working.add("user", user_input)
        self.working.add("assistant", agent_response)
        for content, kind, importance in extract_memories(agent_response):
            self.long_term.add(content, kind=kind, importance=importance)
        if self.working.is_overflow():
            summary = self.working.compact(self.summarizer)
            if summary:
                self.compaction_count += 1
                self.long_term.add(summary, kind="summary", importance=0.7)

    def context_for(self, query: str, k: int = 5) -> str:
        """组装新的一轮会收到的上下文：相关记忆 + 当前窗口。"""

        memories = self.long_term.retrieve(query, k=k)
        lines = ["[Long-term memory]" if memories else "[Long-term memory]\n(none)"]
        for item in memories:
            lines.append(f"- [{item.kind}] {item.content}")
        lines.append("[Working memory]")
        for message in self.working.messages:
            lines.append(f"{message.role}: {message.content}")
        return "\n".join(lines)

    def stats(self) -> dict:
        return {
            "working_tokens": self.working.tokens(),
            "working_messages": len(self.working.messages),
            "working_max_tokens": self.working.max_tokens,
            "long_term_items": len(self.long_term),
            "merge_count": self.long_term.merge_count,
            "rehydration_count": self.working.rehydration_count,
            "compaction_count": self.compaction_count,
        }


if __name__ == "__main__":  # pragma: no cover
    memory = AgentMemory(working_max_tokens=70, keep_recent=4)
    turns = [
        ("我们决定用 PostgreSQL 存储结构化数据。", "好的，已记录：数据库使用 PostgreSQL。"),
        ("向量检索用 Milvus，需要单独部署。", "明白，Milvus 是向量库，部署是待办项。"),
        ("前端框架改为 Next.js 15。", "记录：前端采用 Next.js 15。"),
        ("认证流程使用 Bearer Token，登录后需要刷新令牌。", "已记录认证和令牌刷新逻辑。"),
        ("CI 失败的原因通常是依赖版本不兼容。", "记住：CI 失败常见原因是依赖版本。"),
    ]
    for user, assistant in turns:
        memory.remember_turn(user, assistant)
        print(f"turn -> {memory.stats()}")

    print("\n===== 查询：数据库用什么？ =====")
    print(memory.context_for("数据库用什么存储"))
    print("\n===== 查询：前端框架 =====")
    print(memory.context_for("前端框架是什么"))
