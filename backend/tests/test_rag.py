"""
Tests for the RAG pipeline. They use a FAKE embedder (word hashing) so they run
fast, offline and in CI without downloading the real embedding model.
"""
import re
import uuid
import zlib

import numpy as np
import pytest
from fastapi.testclient import TestClient

import faiss
import rag
from main import app


def fake_embed(texts):
    """Turn each text into a 64-number vector by hashing its words. Similar words -> similar vectors."""
    vectors = np.zeros((len(texts), 64), dtype="float32")
    for row, text in enumerate(texts):
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            vectors[row, zlib.crc32(word.encode()) % 64] += 1.0
    faiss.normalize_L2(vectors)
    return vectors


@pytest.fixture(autouse=True)
def isolated_rag(monkeypatch, tmp_path):
    monkeypatch.setattr(rag, "RAG_DIR", tmp_path / "rag")
    monkeypatch.setattr(rag, "embed_texts", fake_embed)


# ── chunking ────────────────────────────────────────────────────────────────

def test_split_text_respects_size_and_has_no_empty_chunks():
    text = ("This is a sentence about invoices. " * 100).strip()
    chunks = rag.split_text(text, size=200, overlap=40)
    assert len(chunks) > 5
    assert all(c.strip() for c in chunks)
    assert all(len(c) <= 200 for c in chunks)


def test_split_text_overlaps_neighbours():
    words = " ".join(f"word{i}" for i in range(300))
    chunks = rag.split_text(words, size=200, overlap=50)
    # the end of one chunk reappears at the start of the next
    tail = chunks[0].split()[-1]
    assert tail in chunks[1]


def test_split_text_does_not_lose_text_without_spaces():
    text = "x" * 5000
    chunks = rag.split_text(text, size=800, overlap=100)
    assert sum(len(c) for c in chunks) >= 5000


def test_split_text_empty_and_bad_overlap():
    assert rag.split_text("   ") == []
    with pytest.raises(ValueError):
        rag.split_text("hello", size=10, overlap=10)


def test_chunk_pages_keeps_page_numbers():
    chunks = rag.chunk_pages([(1, "alpha beta gamma"), (7, "delta epsilon")])
    assert [c["page"] for c in chunks] == [1, 7]


# ── index and search ────────────────────────────────────────────────────────

def make_pages():
    filler = "General text about nothing in particular. " * 30
    pages = [(n, f"Page {n}. {filler}") for n in range(1, 31)]
    pages[24] = (25, "Page 25. The warranty period for the compressor is 37 months. " + filler)
    return pages


def test_search_finds_the_right_page():
    doc_id = str(uuid.uuid4())
    n = rag.build_index(doc_id, make_pages())
    assert n > 30
    results = rag.search(doc_id, "How long is the compressor warranty period?")
    assert results[0]["page"] == 25
    assert "37 months" in results[0]["text"]
    assert len(results) == rag.TOP_K


def test_search_without_index_returns_none():
    assert rag.search(str(uuid.uuid4()), "anything") is None


def test_delete_index_removes_files():
    doc_id = str(uuid.uuid4())
    rag.build_index(doc_id, [(1, "some text to index")])
    assert rag.has_index(doc_id)
    rag.delete_index(doc_id)
    assert not rag.has_index(doc_id)


def test_bad_doc_id_is_rejected():
    with pytest.raises(ValueError):
        rag.delete_index("../etc")


def test_build_index_with_no_text_fails():
    with pytest.raises(ValueError):
        rag.build_index(str(uuid.uuid4()), [(1, "   ")])


# ── upload -> chat through the API ──────────────────────────────────────────

@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def new_token(client):
    creds = {"name": "RAG Tester", "email": f"rag_{uuid.uuid4().hex[:8]}@example.com", "password": "Test@12345"}
    return client.post("/auth/register", json=creds).json()["token"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_upload_then_chat_returns_answer_with_sources(client, monkeypatch):
    import main

    pages = make_pages()
    monkeypatch.setattr(main, "process_document",
                        lambda name, raw: {"text": "\n".join(t for _, t in pages), "image_description": None, "pages": pages})
    monkeypatch.setattr(main, "generate_summary", lambda text, img=None: "- a fake summary")
    seen = {}

    def fake_answer(question, sources):
        seen["sources"] = sources
        return "The warranty is 37 months [1]."

    monkeypatch.setattr(main, "answer_from_sources", fake_answer)

    token = new_token(client)
    up = client.post("/upload", files={"file": ("manual.pdf", b"%PDF-1.4 fake", "application/pdf")}, headers=auth(token))
    assert up.status_code == 200, up.text
    assert up.json()["chunk_count"] > 30
    doc_id = up.json()["session_id"]

    chat = client.post("/chat", json={"session_id": doc_id, "question": "How long is the compressor warranty period?"},
                       headers=auth(token))
    assert chat.status_code == 200, chat.text
    body = chat.json()
    assert "37 months" in body["answer"]
    assert body["sources"][0]["page"] == 25
    assert len(seen["sources"]) == rag.TOP_K  # the model got only the top chunks, not the whole document

    # survives a "restart": nothing is kept in memory, the index is on disk
    assert rag.has_index(doc_id)

    # another user cannot read this document
    other = new_token(client)
    denied = client.post("/chat", json={"session_id": doc_id, "question": "hi"}, headers=auth(other))
    assert denied.status_code == 404

    # deleting the document removes its index too
    assert client.delete(f"/history/{doc_id}", headers=auth(token)).status_code == 200
    assert not rag.has_index(doc_id)


def test_chat_for_document_without_index_asks_to_reupload(client, monkeypatch):
    import main

    pages = [(1, "A short document about invoices and payments.")]
    monkeypatch.setattr(main, "process_document",
                        lambda name, raw: {"text": pages[0][1], "image_description": None, "pages": pages})
    monkeypatch.setattr(main, "generate_summary", lambda text, img=None: "- summary")
    token = new_token(client)
    up = client.post("/upload", files={"file": ("a.pdf", b"%PDF-1.4 fake", "application/pdf")}, headers=auth(token))
    doc_id = up.json()["session_id"]
    rag.delete_index(doc_id)  # simulate a document from before RAG existed
    r = client.post("/chat", json={"session_id": doc_id, "question": "hello"}, headers=auth(token))
    assert r.status_code == 400
    assert "upload it again" in r.json()["detail"]


def test_groq_failure_gives_clean_502_and_no_orphan_files(client, monkeypatch):
    import main
    from summarizer import LLMError

    pages = [(1, "A short document about invoices and payments.")]
    monkeypatch.setattr(main, "process_document",
                        lambda name, raw: {"text": pages[0][1], "image_description": None, "pages": pages})

    def boom(text, img=None):
        raise LLMError("Groq API error 404: model_not_found")

    monkeypatch.setattr(main, "generate_summary", boom)
    token = new_token(client)
    r = client.post("/upload", files={"file": ("a.pdf", b"%PDF-1.4 fake", "application/pdf")}, headers=auth(token))
    assert r.status_code == 502
    assert "model_not_found" not in r.text  # raw provider errors are not shown to users
    assert list(rag.RAG_DIR.glob("*")) == []  # the half-built index was cleaned up
