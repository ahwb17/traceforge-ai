import pytest

from app.train import chunking
from app.train.chunking import chunk_markdown, chunk_text


def _reconstruct(chunks) -> str:
    """Losslessly reassemble the source, modulo whitespace introduced by joins."""

    return "".join(chunk.text for chunk in chunks)


def test_plain_text_splits_on_paragraph_and_respects_size_limit() -> None:
    text = ("第一段说明登录流程。" * 12) + "\n\n" + ("第二段说明刷新令牌。" * 12) + "\n\n" + ("第三段说明退出。" * 12)

    chunks = chunk_text(text, chunk_size=200, overlap=20)

    assert len(chunks) >= 2
    assert all(len(chunk.text) <= 200 for chunk in chunks)


def test_paragraphs_are_preserved_when_they_fit_together() -> None:
    text = "第一段内容。" + "\n\n" + "第二段内容。"

    chunks = chunk_text(text, chunk_size=200, overlap=0)

    assert chunks[0].text == text


def test_chinese_sentence_boundaries_are_preferred() -> None:
    text = "这是第一个句子。这是第二个句子！这是第三个句子？这是第四个句子。"

    chunks = chunk_text(text, chunk_size=20, overlap=0)

    assert len(chunks) > 1
    # Every chunk must end at a sentence terminator except the final one.
    for chunk in chunks[:-1]:
        assert chunk.text.rstrip()[-1] in "。！？!?；;"


def test_overlap_starts_at_a_readable_boundary() -> None:
    text = "第一句是完整的一句话。第二句也是完整的一句话。第三句用来验证重叠起点。"

    chunks = chunk_text(text, chunk_size=20, overlap=8)

    assert len(chunks) >= 2
    # The overlapping prefix of a later chunk should begin at a sentence start.
    second = chunks[1].text
    assert second.startswith("第二句") or second.startswith("第三句")


def test_invalid_parameters_raise_value_error() -> None:
    with pytest.raises(ValueError):
        chunk_text("content", chunk_size=0)
    with pytest.raises(ValueError):
        chunk_text("content", chunk_size=100, overlap=100)
    with pytest.raises(ValueError):
        chunk_text("content", chunk_size=100, overlap=-1)


def test_empty_and_whitespace_input_yield_no_chunks() -> None:
    assert chunk_text("") == []
    assert chunk_text("   \n\t\n  ") == []


def test_chunk_ids_are_stable_and_unique() -> None:
    text = "句子一。" * 30

    first = chunk_text(text, chunk_size=20, overlap=0)
    second = chunk_text(text, chunk_size=20, overlap=0)

    assert [chunk.chunk_id for chunk in first] == [chunk.chunk_id for chunk in second]
    assert len({chunk.chunk_id for chunk in first}) == len(first)


def test_no_content_is_lost_for_plain_text() -> None:
    text = ("这是一段中文。" * 50) + "\n\n" + ("Another English sentence. " * 30)

    chunks = chunk_text(text, chunk_size=120, overlap=0)

    original = "".join(text.split())
    rebuilt = "".join(_reconstruct(chunks).split())
    assert rebuilt == original


def test_line_numbers_track_the_source() -> None:
    text = "第一行内容。\n第二行内容。\n第三行内容。\n第四行内容。"

    chunks = chunk_text(text, chunk_size=10, overlap=0)

    assert chunks[0].start_line == 1
    assert all(chunk.start_line <= chunk.end_line for chunk in chunks)
    assert chunks[-1].end_line == 4


def test_oversized_single_sentence_is_hard_cut_without_loss() -> None:
    text = "无标点的超长句子" + "很长的内容" * 40

    chunks = chunk_text(text, chunk_size=25, overlap=0)

    assert all(len(chunk.text) <= 25 for chunk in chunks)
    assert _reconstruct(chunks) == text


def test_markdown_preserves_heading_context() -> None:
    text = "# 认证\n\n这段介绍令牌校验。\n\n## 刷新令牌\n\n刷新令牌在每次交换后轮换。\n\n## 退出\n\n退出会吊销令牌。"

    chunks = chunk_markdown(text, chunk_size=20, overlap=0)

    sections = [chunk.section for chunk in chunks]
    assert ("认证", "刷新令牌") in sections
    assert ("认证", "退出") in sections


def test_markdown_keeps_code_fences_balanced() -> None:
    text = "# 示例\n\n```python\ndef rotate(token: str) -> str:\n    return token + '-rotated'\n```\n\n正文结束。"

    chunks = chunk_markdown(text, chunk_size=40, overlap=0)

    code_chunks = [chunk for chunk in chunks if chunk.text.lstrip().startswith("```")]
    assert code_chunks
    for chunk in code_chunks:
        assert chunk.text.count("```") == 2


def test_markdown_oversized_fence_is_split_without_breaking_it() -> None:
    fence = "```python\n" + "\n".join(f"line_{index} = {index}" for index in range(50)) + "\n```"

    chunks = chunk_markdown(f"# 长代码\n\n{fence}", chunk_size=120, overlap=0)

    code_chunks = [chunk for chunk in chunks if "```" in chunk.text]
    assert all(chunk.text.count("```") == 2 for chunk in code_chunks)
    assert all(len(chunk.text) <= 120 for chunk in code_chunks)
    # Every body line is preserved exactly once across the fence fragments.
    body_lines = [line for chunk in code_chunks for line in chunk.text.splitlines() if line.startswith("line_")]
    assert body_lines == [f"line_{index} = {index}" for index in range(50)]


def test_document_chunk_count_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chunking, "_MAX_CHUNKS", 2)

    with pytest.raises(ValueError, match="chunk limit"):
        chunk_text("abcdefgh", chunk_size=2, overlap=0)
