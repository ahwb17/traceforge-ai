from app.train.chunking import chunk_code, chunk_csv, chunk_document, chunk_json, chunk_pr_files


def test_json_strategy_keeps_top_level_fields_whole() -> None:
    text = '{\n  "alpha": "' + "a" * 60 + '",\n  "beta": "' + "b" * 60 + '"\n}'

    chunks = chunk_json(text, chunk_size=40)

    assert len(chunks) == 2
    assert {chunk.metadata["json_path"] for chunk in chunks} == {"$.alpha", "$.beta"}
    alpha = next(chunk for chunk in chunks if chunk.metadata["json_path"] == "$.alpha")
    assert "a" * 60 in alpha.text


def test_json_small_document_is_single_chunk() -> None:
    chunks = chunk_json('{"name": "demo", "version": "1.0.0"}', chunk_size=200)

    assert len(chunks) == 1
    assert chunks[0].metadata["json_path"] == "$"
    assert '"name": "demo"' in chunks[0].text


def test_csv_strategy_repeats_header_every_chunk() -> None:
    text = "id,name\n1,Alice\n2,Bob\n3,Carol\n4,David"

    chunks = chunk_csv(text, chunk_size=25)

    assert len(chunks) >= 2
    assert all(chunk.text.splitlines()[0] == "id,name" for chunk in chunks)
    assert all(chunk.metadata["row_start"] <= chunk.metadata["row_end"] for chunk in chunks)
    # every data row appears exactly once across the chunks
    rows = [line for chunk in chunks for line in chunk.text.splitlines()[1:]]
    assert rows == ["1,Alice", "2,Bob", "3,Carol", "4,David"]


def test_code_strategy_uses_ast_symbols_for_python() -> None:
    source = (
        "import os\n"
        "\n"
        "def load_settings() -> dict:\n"
        "    return {}\n"
        "\n"
        "class TokenService:\n"
        "    def issue(self):\n"
        "        return 'token'\n"
    )

    chunks = chunk_code(source, "app/token_service.py", chunk_size=200)

    symbols = {chunk.metadata["symbol"] for chunk in chunks}
    assert {"module", "load_settings", "TokenService"} <= symbols
    function = next(chunk for chunk in chunks if chunk.metadata["symbol"] == "load_settings")
    assert function.metadata["symbol_kind"] == "function"
    assert function.start_line == 3
    assert function.end_line == 4


def test_code_strategy_recognizes_typescript_symbols() -> None:
    source = (
        "import { api } from './api';\n"
        "\n"
        "export async function loadUser(id: string) {\n"
        "  return api.get(`/users/${id}`);\n"
        "}\n"
        "\n"
        "export const saveUser = async (id: string) => {\n"
        "  return api.post(`/users/${id}`);\n"
        "};\n"
    )

    chunks = chunk_code(source, "src/users.ts", chunk_size=200)

    symbols = {chunk.metadata["symbol"] for chunk in chunks}
    assert {"module", "loadUser", "saveUser"} <= symbols
    assert all(chunk.metadata["language"] == "ts" for chunk in chunks)


def test_pr_files_strategy_tags_each_chunk_with_filename() -> None:
    files = [
        {"filename": "src/auth.py", "patch": "def login():\n    pass\n"},
        {"filename": "src/db.py", "patch": "def connect():\n    pass\n"},
    ]

    chunks = chunk_pr_files(files, chunk_size=100)

    assert {chunk.metadata["filename"] for chunk in chunks} == {"src/auth.py", "src/db.py"}
    assert all(chunk.metadata["chunk_index"] == 0 for chunk in chunks)


def test_document_dispatcher_routes_by_extension() -> None:
    csv_chunks = chunk_document("id,name\n1,Alice\n2,Bob", "data.csv", chunk_size=20, overlap=0)
    json_chunks = chunk_document('{"name": "demo"}', "package.json", chunk_size=100, overlap=0)
    md_chunks = chunk_document("# Title\n\nbody", "readme.md", chunk_size=100, overlap=0)
    txt_chunks = chunk_document("plain text", "notes.txt", chunk_size=100, overlap=0)

    assert csv_chunks[0].text.splitlines()[0] == "id,name"
    assert json_chunks[0].metadata["json_path"] == "$"
    assert md_chunks[0].section == ("Title",)
    assert txt_chunks[0].text == "plain text"
