"""Deterministic control plane for retrieval-augmented generation agents."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

load_dotenv()

class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in ("method", "path", "status_code", "duration_ms"):
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"))


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    handlers=[logging.StreamHandler()],
)
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(JsonLogFormatter())
logger = logging.getLogger("governor")

DB_PATH = os.getenv("GOVERNOR_DB", "./governor.db")
CHROMA_PATH = os.getenv("CHROMA_PATH", "./chroma_db")
RAG_COLLECTION = os.getenv("RAG_COLLECTION", "governor-documents")
RAG_MODEL = os.getenv("RAG_MODEL", os.getenv("OLLAMA_MODEL", "llama3.2"))
RAG_EMBEDDING_MODEL = os.getenv("RAG_EMBEDDING_MODEL", os.getenv("EMBED_MODEL", "nomic-embed-text"))
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
RAG_TOP_K = int(os.getenv("RAG_TOP_K", "4"))
OPERATOR_KEY = os.getenv("GOVERNOR_OPERATOR_KEY", "")
PROMETHEUS_BEARER_TOKEN = os.getenv("PROMETHEUS_BEARER_TOKEN", "")
REFUSAL = "I cannot answer from the supplied sources."
WORD_RE = re.compile(r"[A-Za-z0-9']+")
NEGATION_RE = re.compile(
    r"\b(?:not|never|no|none|neither|nor|without|cannot|can't|isn't|aren't|"
    r"doesn't|don't|won't|wouldn't|fails?|failed)\b",
    re.IGNORECASE,
)
NUMBER_RE = re.compile(
    r"(?<!\w)(?:[$€£]\s*)?\d+(?:[.,]\d+)*(?:\s*%|\s+percent)?",
    re.IGNORECASE,
)
CLAUSE_SPLIT_RE = re.compile(
    r"[.!?;:\n]+|\b(?:and|but|however|whereas)\b",
    re.IGNORECASE,
)
SENTRY_DSN = os.getenv("SENTRY_DSN", "")

if SENTRY_DSN:
    import sentry_sdk

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
        send_default_pii=False,
    )


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def init_db() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with _connect() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS agents (
                agent_id TEXT PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1,
                balance REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cache (
                cache_key TEXT PRIMARY KEY, answer TEXT NOT NULL,
                doc_version TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS retr_cache (
                cache_key TEXT PRIMARY KEY, chunks TEXT NOT NULL,
                doc_version TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS loops (
                id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL,
                agent_id TEXT NOT NULL, decision TEXT NOT NULL,
                payload TEXT NOT NULL, previous_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cycle (
                id INTEGER PRIMARY KEY CHECK (id = 1), request_count INTEGER NOT NULL,
                restricted INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL
            );
            INSERT OR IGNORE INTO cycle(id, request_count, restricted, updated_at)
                VALUES (1, 0, 0, 0);
            """
        )
        cache_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(cache)").fetchall()
        }
        if "doc_version" not in cache_columns:
            db.execute(
                "ALTER TABLE cache ADD COLUMN doc_version TEXT NOT NULL DEFAULT ''"
            )


def _ngrams(text: str, size: int) -> set[tuple[str, ...]]:
    words = [word.lower() for word in WORD_RE.findall(text)]
    return set(zip(*(words[index:] for index in range(size)))) if len(words) >= size else set()


def _overlap(left: str, right: str, size: int) -> float:
    source = _ngrams(right, size)
    candidate = _ngrams(left, size)
    return len(candidate & source) / len(candidate) if candidate else 0.0


def noise_gate(query: str) -> bool:
    """Return true when a query contains enough signal to process."""
    words = WORD_RE.findall(query or "")
    if len(words) < 3:
        return False
    return len("".join(words)) >= 8 and len(set(word.lower() for word in words)) >= 2


def identity_gate(agent_id: str) -> bool:
    with _connect() as db:
        agent = db.execute("SELECT active FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
    return bool(agent and agent["active"])


def loop_gate(agent_id: str, now: float | None = None) -> bool:
    """Record a request and reject an agent's fourth request in 300 seconds."""
    current = time.time() if now is None else now
    with _connect() as db:
        db.execute("DELETE FROM loops WHERE created_at < ?", (current - 300,))
        count = db.execute(
            "SELECT COUNT(*) FROM loops WHERE agent_id = ? AND created_at >= ?",
            (agent_id, current - 300),
        ).fetchone()[0]
        allowed = count < 3
        if allowed:
            db.execute("INSERT INTO loops(agent_id, created_at) VALUES (?, ?)", (agent_id, current))
        return allowed


def citation_check(answer: str, source_chunks: Iterable[str]) -> bool:
    """Apply conservative lexical checks; this is not a factual entailment proof."""
    if answer.strip() == REFUSAL:
        return True
    chunks = [chunk for chunk in source_chunks if chunk]
    quotes = re.findall(r'["\u201c](.*?)["\u201d]', answer, flags=re.DOTALL)
    if not chunks:
        return False
    if quotes and not all(
        max((_overlap(quote, chunk, 5) for chunk in chunks), default=0.0) >= 0.90
        for quote in quotes
    ):
        return False

    prose = re.sub(r'["\u201c].*?["\u201d]', " ", answer, flags=re.DOTALL)
    claims = [claim.strip() for claim in CLAUSE_SPLIT_RE.split(prose) if claim.strip()]
    source_claims = [
        claim.strip()
        for chunk in chunks
        for claim in CLAUSE_SPLIT_RE.split(chunk)
        if claim.strip()
    ]
    for claim in claims:
        claim_numbers = set(NUMBER_RE.findall(claim))
        claim_is_negated = bool(NEGATION_RE.search(claim))
        supported = False
        for source in source_claims:
            if bool(NEGATION_RE.search(source)) != claim_is_negated:
                continue
            if not claim_numbers.issubset(NUMBER_RE.findall(source)):
                continue
            if _overlap(claim, source, 3) >= 0.35:
                supported = True
                break
        if not supported:
            return False
    return bool(quotes or claims)


def hash_collection_contents(collection: Any) -> str:
    """Hash document IDs, text, and metadata into a collection version."""
    data = collection.get(include=["documents", "metadatas"])
    rows = []
    for index, document in enumerate(data.get("documents") or []):
        rows.append({
            "id": (data.get("ids") or [""] * len(data.get("documents") or []))[index],
            "document": document,
            "metadata": (data.get("metadatas") or [{}] * len(data.get("documents") or []))[index],
        })
    payload = json.dumps(sorted(rows, key=lambda row: row["id"]), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _vector_store() -> Any:
    """Create the persistent Chroma store only when a live RAG request needs it."""
    from langchain_community.vectorstores import Chroma
    from langchain_ollama import OllamaEmbeddings

    return Chroma(
        collection_name=RAG_COLLECTION,
        persist_directory=CHROMA_PATH,
        embedding_function=OllamaEmbeddings(model=RAG_EMBEDDING_MODEL, base_url=OLLAMA_BASE_URL),
    )


def _rag_retrieve(query: str, top_k: int = RAG_TOP_K) -> list[str]:
    documents = _vector_store().similarity_search(query, k=top_k)
    return [document.page_content for document in documents]


def _rag_document_version() -> str:
    return hash_collection_contents(_vector_store()._collection)


def _rag_generate(query: str, source_chunks: list[str]) -> str:
    from langchain_ollama import ChatOllama

    prompt = (
        "Answer the question using only the supplied sources. "
        f"If the sources do not answer it, say exactly: {REFUSAL}\n\n"
        f"Sources:\n{chr(10).join(source_chunks)}\n\nQuestion: {query}"
    )
    response = ChatOllama(model=RAG_MODEL, temperature=0, base_url=OLLAMA_BASE_URL).invoke(prompt)
    return str(response.content)


def verify_chain() -> bool:
    with _connect() as db:
        entries = db.execute("SELECT * FROM log ORDER BY id").fetchall()
    previous = ""
    for entry in entries:
        payload = json.dumps({"request_id": entry["request_id"], "agent_id": entry["agent_id"], "decision": entry["decision"], "payload": entry["payload"], "created_at": entry["created_at"]}, sort_keys=True, separators=(",", ":"))
        expected = hashlib.sha256((previous + payload).encode()).hexdigest()
        if entry["previous_hash"] != previous or entry["entry_hash"] != expected:
            return False
        previous = entry["entry_hash"]
    return True


def _log(request_id: str, agent_id: str, decision: str, payload: dict[str, Any]) -> None:
    now = time.time()
    with _connect() as db:
        previous = db.execute("SELECT entry_hash FROM log ORDER BY id DESC LIMIT 1").fetchone()
        previous_hash = previous[0] if previous else ""
        encoded = json.dumps({"request_id": request_id, "agent_id": agent_id, "decision": decision, "payload": json.dumps(payload, sort_keys=True), "created_at": now}, sort_keys=True, separators=(",", ":"))
        entry_hash = hashlib.sha256((previous_hash + encoded).encode()).hexdigest()
        db.execute("INSERT INTO log(request_id, agent_id, decision, payload, previous_hash, entry_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (request_id, agent_id, decision, json.dumps(payload, sort_keys=True), previous_hash, entry_hash, now))


def _cycle() -> None:
    with _connect() as db:
        db.execute("UPDATE cycle SET request_count = request_count + 1, updated_at = ? WHERE id = 1", (time.time(),))
        count = db.execute("SELECT request_count FROM cycle WHERE id = 1").fetchone()[0]
        if count % 60 == 0 and not verify_chain():
            db.execute("UPDATE cycle SET restricted = 1 WHERE id = 1")


def govern(
    agent_id: str,
    query: str,
    retrieve: Callable[[str], list[str]],
    generate: Callable[[str, list[str]], str],
    request_id: str | None = None,
    document_version: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Run the complete deterministic path around caller-supplied RAG functions."""
    request_id = request_id or hashlib.sha256(f"{agent_id}:{query}".encode()).hexdigest()[:16]
    with _connect() as db:
        restricted = db.execute("SELECT restricted FROM cycle WHERE id = 1").fetchone()[0]
    if not identity_gate(agent_id):
        decision = {"released": False, "reason": "identity"}
    elif restricted:
        decision = {"released": False, "reason": "operator_restriction"}
    elif not noise_gate(query):
        decision = {"released": False, "reason": "noise_gate"}
    elif not loop_gate(agent_id):
        decision = {"released": False, "reason": "loop_gate"}
    else:
        retrieval_key = hashlib.sha256(query.strip().lower().encode()).hexdigest()
        chunks = None
        if document_version is None:
            chunks = retrieve(query)
            doc_version = hashlib.sha256(
                json.dumps(chunks, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
        else:
            doc_version = document_version()
        with _connect() as db:
            cached = db.execute(
                "SELECT answer FROM cache WHERE cache_key = ? AND doc_version = ?",
                (retrieval_key, doc_version),
            ).fetchone()
        if cached:
            decision = {"released": True, "answer": cached[0], "source": "exact_cache"}
        else:
            with _connect() as db:
                retrieval = db.execute(
                    "SELECT chunks FROM retr_cache WHERE cache_key = ? AND doc_version = ?",
                    (retrieval_key, doc_version),
                ).fetchone()
            if retrieval:
                chunks = json.loads(retrieval[0])
            else:
                if chunks is None:
                    chunks = retrieve(query)
                with _connect() as db:
                    db.execute(
                        "INSERT OR REPLACE INTO retr_cache(cache_key, chunks, doc_version, created_at) VALUES (?, ?, ?, ?)",
                        (retrieval_key, json.dumps(chunks), doc_version, time.time()),
                    )
            with _connect() as db:
                charged = db.execute(
                    "UPDATE agents SET balance = balance - 1 "
                    "WHERE agent_id = ? AND balance >= 1",
                    (agent_id,),
                )
            if charged.rowcount != 1:
                decision = {"released": False, "reason": "precharged_spend"}
                _log(request_id, agent_id, "hold", decision)
                _cycle()
                return decision
            try:
                answer = generate(query, chunks)
            except Exception:
                with _connect() as db:
                    db.execute(
                        "UPDATE agents SET balance = balance + 1 WHERE agent_id = ?",
                        (agent_id,),
                    )
                decision = {
                    "released": False,
                    "reason": "generation_failed",
                    "budget": "refunded",
                }
                _log(request_id, agent_id, "generation_failed", decision)
                _cycle()
                raise
            released = citation_check(answer, chunks)
            decision = {"released": released, "answer": answer, "reason": "citation_check" if not released else "rag"}
            if released:
                with _connect() as db:
                    db.execute(
                        "INSERT OR REPLACE INTO cache(cache_key, answer, doc_version, created_at) VALUES (?, ?, ?, ?)",
                        (retrieval_key, answer, doc_version, time.time()),
                    )
    _log(request_id, agent_id, "release" if decision["released"] else "hold", decision)
    _cycle()
    return decision


class AgentRequest(BaseModel):
    agent_id: str
    initial_balance: float = 10


class GovernRequest(BaseModel):
    agent_id: str
    query: str
    source_chunks: list[str] = []
    answer: str
    request_id: str | None = None


class IngestRequest(BaseModel):
    documents: list[str]


class RagRequest(BaseModel):
    agent_id: str
    query: str
    top_k: int = RAG_TOP_K
    request_id: str | None = None


class AuditCheckpointRequest(BaseModel):
    entry_count: int
    head_hash: str


class StructuredRequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable[..., Any]) -> Response:
        started_at = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            logger.info(
                "http_request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": status_code,
                    "duration_ms": round((time.perf_counter() - started_at) * 1000, 2),
                },
            )


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Deterministic RAG Governor", lifespan=lifespan)
app.add_middleware(StructuredRequestLoggingMiddleware)


def _operator_required(key: str | None) -> None:
    if not OPERATOR_KEY or key is None or not hmac.compare_digest(key, OPERATOR_KEY):
        raise HTTPException(status_code=403, detail="operator key required")


@app.post("/admin/agent")
def register_agent(request: AgentRequest, x_operator_key: str | None = Header(default=None)) -> dict[str, str]:
    _operator_required(x_operator_key)
    if request.initial_balance < 0:
        raise HTTPException(status_code=422, detail="initial_balance must be non-negative")
    with _connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO agents(agent_id, balance, created_at) VALUES (?, ?, ?)",
            (request.agent_id, request.initial_balance, time.time()),
        )
    return {"status": "registered", "agent_id": request.agent_id}


@app.post("/admin/refresh")
def refresh(x_operator_key: str | None = Header(default=None)) -> dict[str, str]:
    _operator_required(x_operator_key)
    with _connect() as db:
        db.execute("UPDATE cycle SET restricted = 0, request_count = 0, updated_at = ? WHERE id = 1", (time.time(),))
    return {"status": "refreshed"}


@app.get("/admin/audit/checkpoint")
def audit_checkpoint(x_operator_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Return a chain head for an operator to persist in an external system."""
    _operator_required(x_operator_key)
    if not verify_chain():
        raise HTTPException(status_code=503, detail="audit chain is invalid")
    with _connect() as db:
        entry_count = db.execute("SELECT COUNT(*) FROM log").fetchone()[0]
        latest = db.execute(
            "SELECT entry_hash, created_at FROM log ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return {
        "format_version": 1,
        "entry_count": entry_count,
        "head_hash": latest["entry_hash"] if latest else "",
        "created_at": latest["created_at"] if latest else None,
    }


@app.post("/admin/audit/checkpoint/verify")
def verify_audit_checkpoint(
    checkpoint: AuditCheckpointRequest,
    x_operator_key: str | None = Header(default=None),
) -> dict[str, Any]:
    """Compare a previously exported chain head with the retained local log."""
    _operator_required(x_operator_key)
    if checkpoint.entry_count < 0:
        raise HTTPException(status_code=422, detail="entry_count must be non-negative")
    with _connect() as db:
        current_count = db.execute("SELECT COUNT(*) FROM log").fetchone()[0]
        if checkpoint.entry_count == 0:
            anchored_hash = ""
        elif current_count < checkpoint.entry_count:
            anchored_hash = None
        else:
            row = db.execute(
                "SELECT entry_hash FROM log ORDER BY id LIMIT 1 OFFSET ?",
                (checkpoint.entry_count - 1,),
            ).fetchone()
            anchored_hash = row["entry_hash"] if row else None
    valid = verify_chain() and anchored_hash is not None
    if valid:
        valid = (
            checkpoint.head_hash.isascii()
            and hmac.compare_digest(anchored_hash, checkpoint.head_hash)
        )
    return {
        "valid": valid,
        "entry_count": checkpoint.entry_count,
        "current_entry_count": current_count,
    }


@app.post("/govern")
def govern_request(request: GovernRequest) -> dict[str, Any]:
    """Universal adapter for agents and model providers to test governance."""
    return govern(
        agent_id=request.agent_id,
        query=request.query,
        retrieve=lambda _: request.source_chunks,
        generate=lambda _, __: request.answer,
        request_id=request.request_id,
    )


@app.post("/rag/ingest")
def ingest(request: IngestRequest, x_operator_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Add source documents to the persistent Chroma collection."""
    _operator_required(x_operator_key)
    documents = [document.strip() for document in request.documents if document.strip()]
    if not documents:
        raise HTTPException(status_code=422, detail="documents must contain non-empty text")
    from langchain_core.documents import Document

    store = _vector_store()
    ids = [hashlib.sha256(document.encode()).hexdigest() for document in documents]
    store.add_documents([Document(page_content=document) for document in documents], ids=ids)
    return {"status": "ingested", "count": len(documents), "collection": RAG_COLLECTION}


@app.post("/rag/query")
def rag_query(request: RagRequest) -> dict[str, Any]:
    """Retrieve from Chroma and generate through the deterministic governor."""
    if request.top_k < 1 or request.top_k > 20:
        raise HTTPException(status_code=422, detail="top_k must be between 1 and 20")
    return govern(
        agent_id=request.agent_id,
        query=request.query,
        retrieve=lambda query: _rag_retrieve(query, request.top_k),
        generate=_rag_generate,
        request_id=request.request_id,
        document_version=_rag_document_version,
    )


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "chain_valid": verify_chain()}


@app.get("/healthz")
def healthz() -> dict[str, bool]:
    return {"ok": True}


@app.get("/readyz")
def readyz() -> Response:
    try:
        with _connect() as db:
            db.execute("SELECT 1")
        chain_valid = verify_chain()
    except sqlite3.Error:
        logger.exception("readiness_check_failed")
        return Response(
            content=json.dumps({"ok": False, "reason": "database_unavailable"}),
            status_code=503,
            media_type="application/json",
        )
    if not chain_valid:
        return Response(
            content=json.dumps({"ok": False, "reason": "audit_chain_invalid"}),
            status_code=503,
            media_type="application/json",
        )
    return Response(
        content=json.dumps({"ok": True}),
        media_type="application/json",
    )


@app.get("/metrics")
def metrics(authorization: str | None = Header(default=None)) -> Response:
    if not PROMETHEUS_BEARER_TOKEN:
        raise HTTPException(status_code=404, detail="metrics are not enabled")
    expected = f"Bearer {PROMETHEUS_BEARER_TOKEN}"
    if authorization is None or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="bearer token required")
    return Response(
        content=(
            "# HELP governor_up Whether the governor process is serving metrics.\n"
            "# TYPE governor_up gauge\n"
            "governor_up 1\n"
        ),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )