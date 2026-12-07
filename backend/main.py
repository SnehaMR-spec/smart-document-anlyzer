from fastapi import FastAPI, UploadFile, File, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr
from sqlalchemy.orm import Session
from concurrent.futures import ThreadPoolExecutor
import asyncio
import os
import uuid

from database import get_db, init_db, User, Document, ChatMessage
from auth import hash_password, verify_password, create_token, get_current_user
from file_processor import process_document
from document_classifier import classify_document
from summarizer import generate_summary, answer_from_sources, LLMError
import rag

import logging
logging.getLogger("pdfminer").setLevel(logging.ERROR)
from contextlib import asynccontextmanager
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("smart_doc")

ALLOWED_EXTENSIONS = {".pdf"}          # add others only if you want to support them
MAX_UPLOAD_BYTES = 10 * 1024 * 1024    # 10 MB
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield
app = FastAPI(title="Smart Doc Analyzer", redirect_slashes=False, root_path="/api",  lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

UPLOAD_FOLDER = "uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

executor = ThreadPoolExecutor()


@app.on_event("startup")
def startup():
    init_db()


# ── Schemas ────────────────────────────────────────────────────────────────

class RegisterRequest(BaseModel):
    name: str
    email: EmailStr
    password: str

class LoginRequest(BaseModel):
    email: EmailStr
    password: str

class SummarizeRequest(BaseModel):
    session_id: str

class ChatRequest(BaseModel):
    session_id: str
    question: str


# ── Auth Routes ────────────────────────────────────────────────────────────

@app.post("/auth/register")
def register(req: RegisterRequest, db: Session = Depends(get_db)):
    if db.query(User).filter(User.email == req.email).first():
        raise HTTPException(400, "Email already registered")
    user = User(
        name     = req.name,
        email    = req.email,
        password = hash_password(req.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {
        "token": create_token(user.id),
        "user":  {"id": user.id, "name": user.name, "email": user.email},
    }


@app.post("/auth/login")
def login(req: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == req.email).first()
    if not user or not verify_password(req.password, user.password):
        logger.warning("login failed for %s", req.email)
        raise HTTPException(401, "Invalid email or password")
    return {
        "token": create_token(user.id),
        "user":  {"id": user.id, "name": user.name, "email": user.email},
    }


@app.get("/auth/me")
def me(current_user: User = Depends(get_current_user)):
    return {"id": current_user.id, "name": current_user.name, "email": current_user.email}


# ── Document Routes ────────────────────────────────────────────────────────

@app.post("/upload")
async def upload(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        logger.warning("upload rejected: unsupported type %s", ext)
        raise HTTPException(415, "Only PDF files are supported.")

    raw = await file.read()
    if not raw:
        raise HTTPException(422, "Uploaded file is empty.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large (max 10 MB).")
    if not raw.startswith(b"%PDF"):
        raise HTTPException(400, "File content is not a valid PDF.")

    loop   = asyncio.get_event_loop()
    result = await loop.run_in_executor(executor, process_document, file.filename or "upload", raw)

    text              = result["text"]
    image_description = result["image_description"]
    pages             = result.get("pages") or [(1, text)]

    if not text.strip():
        raise HTTPException(422, "Could not extract text from this file.")

    doc_type = classify_document(text)
    doc_id   = str(uuid.uuid4())

    # Build the search index (CPU work) and write the summary (network wait)
    # in worker threads, so the server keeps answering other users meanwhile.
    try:
        n_chunks = await loop.run_in_executor(executor, rag.build_index, doc_id, pages)
    except Exception:
        logger.exception("indexing failed for %s", file.filename)
        raise HTTPException(500, "Could not prepare this document for Q&A.")

    try:
        summary = await loop.run_in_executor(executor, generate_summary, text, image_description)
    except LLMError:
        logger.exception("summary failed for %s", file.filename)
        rag.delete_index(doc_id)
        raise HTTPException(502, "The AI service had a problem. Please try again.")

    doc = Document(
        id         = doc_id,
        user_id    = current_user.id,
        filename   = file.filename,
        doc_type   = doc_type,
        summary    = summary,
        word_count = str(len(text.split())),
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)

    logger.info("upload ok user=%s doc=%s words=%d chunks=%d",
                current_user.id, doc.id, len(text.split()), n_chunks)

    return {
        "session_id":        doc.id,
        "filename":          file.filename,
        "document_type":     doc_type,
        "word_count":        len(text.split()),
        "summary":           summary,
        "image_description": image_description,
        "chunk_count":       n_chunks,
    }


@app.post("/summarize")
def summarize(
    req: SummarizeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = db.query(Document).filter(
        Document.id == req.session_id,
        Document.user_id == current_user.id
    ).first()
    if not doc:
        raise HTTPException(404, "Document not found.")
    return {"summary": doc.summary}


@app.post("/chat")
def chat(
    req: ChatRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = db.query(Document).filter(
        Document.id == req.session_id,
        Document.user_id == current_user.id
    ).first()
    if not doc:
        raise HTTPException(404, "Document not found.")

    # RAG: find the best chunks, then let the model answer from those only.
    sources = rag.search(doc.id, req.question)
    if sources is None:
        raise HTTPException(400, "This document has no search index yet. Please upload it again.")
    try:
        answer = answer_from_sources(req.question, sources)
    except LLMError:
        logger.exception("answer failed for doc=%s", doc.id)
        raise HTTPException(502, "The AI service had a problem. Please try again.")

    db.add(ChatMessage(document_id=doc.id, role="user",      content=req.question))
    db.add(ChatMessage(document_id=doc.id, role="assistant", content=answer))
    db.commit()

    return {
        "answer": answer,
        "sources": [
            {"id": i, "page": s["page"], "score": s["score"], "snippet": s["text"][:300]}
            for i, s in enumerate(sources, start=1)
        ],
    }


# ── History Routes ─────────────────────────────────────────────────────────

@app.get("/history")
def history(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    docs = (
        db.query(Document)
        .filter(Document.user_id == current_user.id)
        .order_by(Document.uploaded_at.desc())
        .all()
    )
    return [
        {
            "id":          d.id,
            "filename":    d.filename,
            "doc_type":    d.doc_type,
            "summary":     d.summary,
            "word_count":  d.word_count,
            "uploaded_at": d.uploaded_at.isoformat(),
        }
        for d in docs
    ]


@app.get("/history/{doc_id}/chat")
def chat_history(
    doc_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = db.query(Document).filter(
        Document.id == doc_id,
        Document.user_id == current_user.id
    ).first()
    if not doc:
        raise HTTPException(404, "Document not found.")
    messages = (
        db.query(ChatMessage)
        .filter(ChatMessage.document_id == doc_id)
        .order_by(ChatMessage.created_at)
        .all()
    )
    return [
        {"role": m.role, "content": m.content, "time": m.created_at.isoformat()}
        for m in messages
    ]


@app.delete("/history/{doc_id}")
def delete_document(
    doc_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    doc = db.query(Document).filter(
        Document.id == doc_id,
        Document.user_id == current_user.id
    ).first()
    if not doc:
        raise HTTPException(404, "Document not found.")
    db.delete(doc)
    db.commit()
    rag.delete_index(doc_id)
    return {"message": "Deleted"}


@app.delete("/session/{session_id}")
def clear_session(session_id: str):
    # Kept so the frontend's reset call keeps working. There is nothing to clear
    # any more: documents live in the database and the search index on disk.
    return {"message": "Session cleared"}


@app.get("/")
def root():
    return {"status": "Smart Doc Analyzer API running"}