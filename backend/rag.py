"""
RAG helpers for Smart Document Analyzer.

The idea, in simple words:
  1. CHUNK   - cut each document into small overlapping pieces ("cards").
  2. EMBED   - turn every card into a list of numbers that captures its meaning.
  3. STORE   - keep the numbers in a FAISS index (a fast "closest meaning" finder)
               and the card text + page number in a JSON file, in the Docker volume.
  4. SEARCH  - turn the question into numbers too and fetch the closest cards.
"""
import json
import logging
import os
import re
import shutil
import threading
from pathlib import Path

import faiss
import numpy as np

logger = logging.getLogger("smart_doc")

# Relative to the working dir (/app in Docker), so it lands inside the db_data
# volume next to smartdoc.db (/app/data).
RAG_DIR = Path(os.getenv("RAG_DIR", "data/rag"))

EMBED_MODEL = os.getenv("EMBED_MODEL", "BAAI/bge-small-en-v1.5")
EMBED_CACHE_DIR = os.getenv("EMBED_CACHE_DIR") or None  # set in the Dockerfile

CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "800"))        # characters per chunk
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "150"))  # characters shared by neighbours
TOP_K = int(os.getenv("TOP_K", "5"))                    # chunks sent to the LLM


# ── 1. Chunking ──────────────────────────────────────────────────────────────

def split_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Cut text into pieces of about `size` characters that share `overlap` characters.

    We try to end a piece at a paragraph, line, sentence or word boundary so that
    ideas are not cut in the middle.
    """
    if overlap >= size:
        raise ValueError("overlap must be smaller than size")
    text = text.strip()
    chunks: list[str] = []
    n = len(text)
    start = 0
    while start < n:
        end = min(start + size, n)
        if end < n:
            # look for a nice place to cut in the last 30% of the window
            window_start = start + int(size * 0.7)
            for sep in ("\n\n", "\n", ". ", " "):
                cut = text.rfind(sep, window_start, end)
                if cut != -1:
                    end = cut + len(sep)
                    break
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
        # do not begin the next piece in the middle of a word
        while start < end and not text[start - 1].isspace() and not text[start].isspace():
            start += 1
    return chunks


def chunk_pages(pages: list[tuple[int, str]]) -> list[dict]:
    """pages = [(page_number, page_text), ...]  ->  [{"page": 3, "text": "..."}, ...]

    Chunks never cross a page boundary, so every chunk has one clear page number
    that we can show as a citation.
    """
    out: list[dict] = []
    for page_no, page_text in pages:
        for piece in split_text(page_text):
            out.append({"page": page_no, "text": piece})
    return out


# ── 2. Embeddings ────────────────────────────────────────────────────────────

_model = None
_model_lock = threading.Lock()


def _get_model():
    """Load the embedding model once (first use), then reuse it."""
    global _model
    with _model_lock:
        if _model is None:
            from fastembed import TextEmbedding  # imported here so tests need no model

            logger.info("loading embedding model %s", EMBED_MODEL)
            _model = TextEmbedding(model_name=EMBED_MODEL, cache_dir=EMBED_CACHE_DIR)
        return _model


def embed_texts(texts: list[str]) -> np.ndarray:
    """Return one normalised vector per text (so inner product == cosine similarity)."""
    model = _get_model()
    vectors = np.array(list(model.embed(texts)), dtype="float32")
    faiss.normalize_L2(vectors)
    return vectors


# ── 3. Storage ───────────────────────────────────────────────────────────────

def _doc_dir(doc_id: str) -> Path:
    # doc ids are UUIDs made by the server; this guard stops path tricks like "../"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id):
        raise ValueError("invalid document id")
    return RAG_DIR / doc_id


def build_index(doc_id: str, pages: list[tuple[int, str]]) -> int:
    """Chunk, embed and save a document. Returns the number of chunks."""
    chunks = chunk_pages(pages)
    if not chunks:
        raise ValueError("no text to index")
    vectors = embed_texts([c["text"] for c in chunks])

    index = faiss.IndexFlatIP(vectors.shape[1])  # exact search; fine for one document
    index.add(vectors)

    folder = _doc_dir(doc_id)
    folder.mkdir(parents=True, exist_ok=True)
    faiss.write_index(index, str(folder / "index.faiss"))
    (folder / "chunks.json").write_text(json.dumps(chunks), encoding="utf-8")
    return len(chunks)


def has_index(doc_id: str) -> bool:
    folder = _doc_dir(doc_id)
    return (folder / "index.faiss").exists() and (folder / "chunks.json").exists()


def delete_index(doc_id: str) -> None:
    shutil.rmtree(_doc_dir(doc_id), ignore_errors=True)


# ── 4. Search ────────────────────────────────────────────────────────────────

def search(doc_id: str, question: str, top_k: int = TOP_K) -> list[dict] | None:
    """Return the best chunks for a question, best first.

    Returns None when this document has no index (for example it was uploaded
    before RAG existed), so the caller can ask the user to upload it again.
    """
    if not has_index(doc_id):
        return None
    folder = _doc_dir(doc_id)
    index = faiss.read_index(str(folder / "index.faiss"))
    chunks = json.loads((folder / "chunks.json").read_text(encoding="utf-8"))

    query = embed_texts([question])
    scores, ids = index.search(query, min(top_k, index.ntotal))

    results = []
    for score, i in zip(scores[0], ids[0]):
        if i == -1:
            continue
        results.append({
            "page": chunks[i]["page"],
            "text": chunks[i]["text"],
            "score": round(float(score), 3),
        })
    return results
