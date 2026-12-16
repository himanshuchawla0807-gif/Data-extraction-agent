import json

import pytest

from backend.rag_index import LocalEmbeddingIndex


def test_changed_document_rebuilds_index(tmp_path):
    index = LocalEmbeddingIndex(tmp_path)
    path = index.ensure_index("case", "file", "report.txt", "Previous revenue: 100")
    index.ensure_index("case", "file", "report.txt", "Current revenue: 200")

    assert index.retrieve(path, "revenue")[0]["text"] == "Current revenue: 200"


@pytest.mark.parametrize("contents", ["{broken", json.dumps({"chunks": []})])
def test_unreadable_or_legacy_index_is_rebuilt(tmp_path, contents):
    index = LocalEmbeddingIndex(tmp_path)
    path = index.ensure_index("case", "file", "report.txt", "Current revenue: 200")
    path.write_text(contents, encoding="utf-8")

    index.ensure_index("case", "file", "report.txt", "Current revenue: 200")

    assert index.retrieve(path, "revenue")[0]["text"] == "Current revenue: 200"


@pytest.mark.parametrize("damage", ["missing", "record", "text", "short", "invalid", "nonfinite"])
def test_valid_json_with_corrupt_chunks_is_rebuilt(tmp_path, damage):
    index = LocalEmbeddingIndex(tmp_path)
    args = ("case", "file", "report.txt", "Current revenue: 200")
    path = index.ensure_index(*args)
    expected = index.retrieve(path, "revenue")
    cached = json.loads(path.read_text())
    chunk = cached["chunks"][0]
    if damage == "missing":
        cached["chunks"].clear()
    elif damage == "record":
        cached["chunks"][0] = None
    elif damage == "text":
        chunk["text"] = "Previous revenue: 100"
    elif damage == "short":
        chunk["embedding"].pop()
    else:
        chunk["embedding"][0] = "bad" if damage == "invalid" else float("nan")
    path.write_text(json.dumps(cached))
    index.ensure_index(*args)
    assert index.retrieve(path, "revenue") == expected
    assert len(json.loads(path.read_text())["chunks"][0]["embedding"]) == index.dimensions


def test_intact_cache_does_not_recompute_embeddings(tmp_path, monkeypatch):
    index = LocalEmbeddingIndex(tmp_path)
    args = ("case", "file", "report.txt", "First line\nSecond line")
    path = index.ensure_index(*args)
    monkeypatch.setattr(index, "_embed", lambda _: pytest.fail("unexpected re-embedding"))
    assert index.ensure_index(*args) == path


@pytest.mark.parametrize("payload", [[], {"chunks": None}, {"chunks": [None, {"embedding": ["x"]}]}])
def test_direct_lookup_tolerates_unusable_index(tmp_path, payload):
    path = tmp_path / "index.json"
    path.write_text(json.dumps(payload))
    assert LocalEmbeddingIndex(tmp_path).retrieve(path, "query") == []
