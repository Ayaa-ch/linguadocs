from __future__ import annotations

from pathlib import Path
import uuid

from starlette.concurrency import run_in_threadpool
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from linguadocs.api.database import AsyncSessionLocal
from linguadocs.api.models import Document
from linguadocs.ingest.parsers import parse
from linguadocs.ingest.language import detect_lang, normalize
from linguadocs.ingest.chunker import chunk_pages


def _process_document(
    file_path: Path,
    doc_id: int | uuid.UUID,
    user_id: int | uuid.UUID,
    filename: str,
) -> tuple[str, int]:
    """Parse, normalise, découpe et indexe un document (à lancer dans un thread)."""
    pages = parse(file_path)

    full_text = "\n".join([p.text for p in pages])
    lang = detect_lang(full_text)

    # Normalisation de chaque page.
    for p in pages:
        p.text = normalize(p.text)

    from linguadocs.settings import settings as _settings

    chunks = chunk_pages(
        pages,
        chunk_size=_settings.chunk_size,
        overlap=_settings.chunk_overlap,
        doc_title=str(filename),
    )

    if not chunks:
        raise ValueError("Aucun chunk généré")

    from linguadocs.retrieval.retrieval import init, index as dense_index

    init(reset=False)

    items = []
    for idx, ch in enumerate(chunks):
        items.append(
            {
                "text": ch["text"],
                "chunk_key": f"{doc_id}#{idx}",
                "doc_id": str(doc_id),
                "lang": lang,
                "page": ch.get("page"),
                "filename": filename,
            }
        )

    dense_index(str(user_id), items)

    return lang, len(pages)


async def index_document(
    doc_id: int | uuid.UUID,
    user_id: int | uuid.UUID,
    file_path: Path,
    session: AsyncSession | None = None,
):
    """Indexe un document, avec ou sans session existante."""
    owns_session = session is None
    if owns_session:
        async with AsyncSessionLocal() as sess:
            return await _run_index(doc_id, user_id, file_path, sess)
    else:
        return await _run_index(doc_id, user_id, file_path, session)  # type: ignore


async def _run_index(
    doc_id: int | uuid.UUID,
    user_id: int | uuid.UUID,
    file_path: Path,
    session: AsyncSession,
):
    result = await session.exec(select(Document).where(Document.id == doc_id, Document.user_id == user_id))
    doc = result.first()
    if not doc:
        result = await session.exec(select(Document).where(Document.id == doc_id))
        doc = result.first()
        if not doc:
            return

    try:
        doc.status = "processing"
        doc.error = None
        await session.commit()

        lang, n_pages = await run_in_threadpool(
            _process_document, file_path, doc_id, user_id, str(doc.filename)
        )

        doc.status = "indexed"
        doc.lang = lang
        doc.n_pages = n_pages
        doc.error = None
        await session.commit()

    except Exception as e:
        try:
            doc.status = "error"
            msg = str(e)
            if "PDF scanné" in msg:
                doc.error = "PDF scanné non supporté"
            else:
                doc.error = msg[:1024]
            await session.commit()
        except Exception:
            pass
