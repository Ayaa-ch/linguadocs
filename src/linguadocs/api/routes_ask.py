import time
import json
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from linguadocs.api.auth import current_user
from linguadocs.api.database import get_session
from linguadocs.api.models import Document, User
from linguadocs.ingest.language import detect_lang, normalize
from linguadocs.llm.client import generate_chat as _generate_chat
from linguadocs.llm.client import generate_chat_stream as _generate_chat_stream
from linguadocs.llm.client import strip_thinking
from linguadocs.llm.prompts import build_messages
from linguadocs.retrieval.retrieval import RerankerUnavailableError, rerank, search, search_hybrid
from linguadocs.settings import settings

router = APIRouter(prefix="/ask", tags=["ask"])

NOT_FOUND = "Je ne trouve pas de réponse dans vos documents."

generate = _generate_chat
generate_chat = _generate_chat
generate_stream = _generate_chat_stream
generate_chat_stream = _generate_chat_stream


class AskRequest(BaseModel):
    question: str
    stream: bool = False
    doc_id: UUID | None = None


@router.post("")
async def ask(
    payload: AskRequest,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    t0 = time.perf_counter()
    question_raw = payload.question.strip()
    if not question_raw:
        return {
            "answer": NOT_FOUND,
            "sources": [],
            "question_lang": "fr",
            "refused": True,
            "latency_ms": {"retrieve": 0, "rerank": 0, "generate": 0, "total": 0},
        }

    # 404 si le document n'appartient pas au user, 409 si non indexé.
    doc_filter: str | None = None
    if payload.doc_id is not None:
        result = await session.exec(
            select(Document).where(Document.id == payload.doc_id, Document.user_id == user.id)
        )
        doc = result.first()
        if not doc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document introuvable")
        if doc.status != "indexed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Document non indexé (statut: {doc.status})",
            )
        doc_filter = str(doc.id)

    # Pipeline unique : hybride -> rerank. La langue reste une métadonnée.
    question_lang = detect_lang(question_raw)
    # Normalisation unique (NFKC + arabe).
    norm_q = normalize(question_raw)

    # Recherche avec filtre user_id obligatoire.
    t_retrieve_start = time.perf_counter()
    hits = search_hybrid(str(user.id), norm_q, k=10, doc_id=doc_filter)
    t_retrieve = int((time.perf_counter() - t_retrieve_start) * 1000)

    if not hits:
        total = int((time.perf_counter() - t0) * 1000)
        return {
            "answer": NOT_FOUND,
            "sources": [],
            "question_lang": question_lang,
            "refused": True,
            "latency_ms": {"retrieve": t_retrieve, "rerank": 0, "generate": 0, "total": total},
        }

    # Refus sur check dense (cosinus) : le score RRF ne discrimine pas le hors-domaine.
    try:
        _dense_check = search(str(user.id), norm_q, k=3, doc_id=doc_filter)
        best = max((getattr(h, "score", 0) or 0) for h in _dense_check) if _dense_check else 0
    except Exception:
        best = 1.0  # ne pas bloquer si le check échoue
    if best < settings.refusal_threshold:
        total = int((time.perf_counter() - t0) * 1000)
        return {
            "answer": NOT_FOUND,
            "sources": [],
            "question_lang": question_lang,
            "refused": True,
            "latency_ms": {"retrieve": t_retrieve, "rerank": 0, "generate": 0, "total": total},
        }

    # Reranker -> Top N (ne reçoit jamais user_id)
    t_rerank_start = time.perf_counter()
    try:
        reranked = rerank(norm_q, hits, top_n=settings.reranker_top_n)
    except RerankerUnavailableError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e),
        ) from e
    t_rerank = int((time.perf_counter() - t_rerank_start) * 1000)

    # Sources : tous les reranked (seuil vérifié avant rerank).
    sources = []
    chunks_for_prompt = []
    for h in reranked:
        pl = getattr(h, "payload", {}) or {}
        score = getattr(h, "score", None)
        src = {
            "doc_id": pl.get("doc_id"),
            "chunk_key": pl.get("chunk_key"),
            "filename": pl.get("filename"),
            "page": pl.get("page"),
            "text": pl.get("text"),
            "score": score,
        }
        sources.append(src)
        chunks_for_prompt.append(src)

    if not sources:
        total = int((time.perf_counter() - t0) * 1000)
        return {
            "answer": NOT_FOUND,
            "sources": [],
            "question_lang": question_lang,
            "refused": True,
            "latency_ms": {"retrieve": t_retrieve, "rerank": t_rerank, "generate": 0, "total": total},
        }

    # Messages system/user ; le LLM ne reçoit jamais user_id.
    system, user = build_messages(question_raw, chunks_for_prompt, question_lang)

    if payload.stream:
        async def event_gen():
            yield f"data: {json.dumps({'sources': sources, 'question_lang': question_lang, 'refused': False, 'latency_ms': {'retrieve': t_retrieve, 'rerank': t_rerank, 'generate': 0, 'total': 0}}, ensure_ascii=False)}\n\n"
            t_gen_start = time.perf_counter()
            try:
                async for token in generate_stream(system, user):
                    yield f"data: {json.dumps({'token': token}, ensure_ascii=False)}\n\n"
            except httpx.ReadTimeout:
                yield f"data: {json.dumps({'error': 'LLM timeout : génération trop lente (>5 min), réessayez.'}, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                return
            t_gen = int((time.perf_counter() - t_gen_start) * 1000)
            total = int((time.perf_counter() - t0) * 1000)
            yield f"data: {json.dumps({'latency_ms': {'retrieve': t_retrieve, 'rerank': t_rerank, 'generate': t_gen, 'total': total}}, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(event_gen(), media_type="text/event-stream")

    t_gen_start = time.perf_counter()
    answer = await generate(system, user)
    answer = strip_thinking(answer)
    t_gen = int((time.perf_counter() - t_gen_start) * 1000)
    total = int((time.perf_counter() - t0) * 1000)
    return {
        "answer": answer,
        "sources": sources,
        "question_lang": question_lang,
        "refused": False,
        "latency_ms": {"retrieve": t_retrieve, "rerank": t_rerank, "generate": t_gen, "total": total},
    }
