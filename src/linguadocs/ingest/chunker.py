from __future__ import annotations

import re

from linguadocs.ingest.parsers import Page


def _split_paragraphs(text: str) -> list[str]:
    parts = re.split(r"\n\s*\n", text)
    return [p.strip() for p in parts if p.strip()]


def _split_sentences(paragraph: str) -> list[str]:
    sentences = re.split(r"(?<=[.!?؟۔])\s+|\n+", paragraph)
    return [s.strip() for s in sentences if s.strip()]


def _tokens(text: str) -> list[str]:
    return text.split()


def chunk_pages(
    pages: list[Page],
    chunk_size: int = 200,
    overlap: int = 40,
    doc_title: str = "",
) -> list[dict]:
    """Découpe en chunks de `chunk_size` mots (whitespace) avec chevauchement."""
    chunks: list[dict] = []
    current_tokens: list[str] = []
    current_page: int | None = None
    chunk_idx = 0

    def flush():
        nonlocal current_tokens, current_page, chunk_idx
        if not current_tokens:
            return
        text = " ".join(current_tokens)
        chunks.append(
            {
                "chunk_key": f"{doc_title}#{chunk_idx}" if doc_title else f"chunk#{chunk_idx}",
                "text": text,
                "page": current_page,
                "doc_title": doc_title,
            }
        )
        if overlap > 0 and len(current_tokens) > overlap:
            current_tokens = current_tokens[-overlap:]
        else:
            current_tokens = []
        chunk_idx += 1

    for page in pages:
        # Découpage récursif : paragraphes -> phrases -> tokens.
        paragraphs = _split_paragraphs(page.text)
        if not paragraphs:
            paragraphs = [page.text]

        for para in paragraphs:
            sentences = _split_sentences(para)
            if not sentences:
                sentences = [para]

            for sent in sentences:
                toks = _tokens(sent)
                if not toks:
                    continue

                pos = 0
                while pos < len(toks):
                    remaining = chunk_size - len(current_tokens)
                    if remaining <= 0:
                        flush()
                        remaining = chunk_size - len(current_tokens)

                    take = min(remaining, len(toks) - pos)
                    if current_page is None:
                        current_page = page.page_number

                    current_tokens.extend(toks[pos : pos + take])
                    pos += take

                    if len(current_tokens) >= chunk_size:
                        flush()
                        if current_tokens:
                            current_page = page.page_number
                        else:
                            current_page = page.page_number


        if current_tokens:
            pass
        else:
            current_page = page.page_number

    if current_tokens:
        text = " ".join(current_tokens)
        chunks.append(
            {
                "chunk_key": f"{doc_title}#{chunk_idx}" if doc_title else f"chunk#{chunk_idx}",
                "text": text,
                "page": current_page,
                "doc_title": doc_title,
            }
        )

    return chunks
