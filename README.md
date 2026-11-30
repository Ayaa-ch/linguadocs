# LinguaDocs — Local Multilingual RAG Assistant

![Login](docs/screenshots/01-login.png)

---

## Interface

| | |
|---|---|
| ![](docs/screenshots/01-login.png) | **Sign in** — email + password, interface in EN / FR / ES / AR, light & dark themes. |
| ![](docs/screenshots/02-welcome.png) | **Workspace** — your documents on the left, the conversation on the right, document viewer (chunks + pages) in a side panel. |
| ![](docs/screenshots/03-answer-ar-rtl.png) | **Cited answer** — answered in the language of the question, clickable `[file, page]` sources, right-to-left layout for Arabic. |

---

## Project

**LinguaDocs** is a multilingual RAG assistant that runs **entirely on your machine** (CPU only, nothing leaves the box).

- Drop your documents (PDF, TXT, MD, DOCX — 50 MB max), ask a question, get an **cited** answer (file + page) in the language of your question.
- Isolation is strict: every user only ever sees their own documents, at every layer of the retrieval stack.
- Four languages end to end: **EN · FR · ES · AR** (with RTL support).

| | |
|---|---|
| Backend | FastAPI · SQLModel · PostgreSQL 16 (SQLite in tests) |
| Vectors | Qdrant — dense + BM25 sparse, RRF fusion, cross-encoder reranker |
| Embeddings | `BAAI/bge-m3` (1024 dims) |
| Reranker | `BAAI/bge-reranker-v2-m3`, top 3 chunks |
| LLM | Ollama `qwen2.5:3b-instruct` (local, SSE streaming) |
| UI | Plain HTML / CSS / JS, no Node, no React |

---

## How to clone

**Requirements**: Python ≥ 3.11, [uv](https://docs.astral.sh/uv/), Docker, [Ollama](https://ollama.com/).

```bash
git clone https://github.com/Ayaa-ch/linguadocs.git
cd linguadocs

uv sync                        # install dependencies (pyproject.toml + uv.lock)

docker compose up -d           # Qdrant (:6333) + PostgreSQL (:5432)
ollama pull qwen2.5:3b-instruct

uv run uvicorn linguadocs.main:app --port 8000
```

| | |
|---|---|
| UI | http://localhost:8000 |
| API (Swagger) | http://127.0.0.1:8000/docs |
| Health check | http://127.0.0.1:8000/health |

Settings (database, Qdrant, Ollama, refusal threshold…) live in `src/linguadocs/settings.py` and can be overridden by a `.env` file at the repository root.

---

## How to test

```bash
uv run pytest -q                 # 52 test functions (in-memory SQLite, mocked LLM)
```

Measurement harnesses:

```bash
uv run python eval/run_hybrid.py --help      # retrieval + rerank evaluation (bge-m3)
uv run python scripts/bench_latency.py       # latency breakdown: ingest → retrieval → rerank → LLM
uv run python scripts/bench_ttft.py          # time to first token per top_n
uv run python scripts/bench_num_predict.py   # throughput vs num_predict
```

---

## What it is / How it works

An uploaded document goes through:

```
PDF / TXT / MD / DOCX
   → parse (pdfplumber / python-docx)      src/linguadocs/ingest/parsers.py
   → Unicode + Arabic normalization         src/linguadocs/ingest/language.py
   → chunking, 200 words (+40 overlap)     src/linguadocs/ingest/chunker.py
   → dense embeddings + BM25 sparse → Qdrant
```

A question goes through:

```
Question
   → normalization                          src/linguadocs/ingest/language.py
   → hybrid retrieval (dense + BM25, RRF fusion), mandatory user_id filter
   → cross-encoder reranker → 3 chunks      src/linguadocs/retrieval/retrieval.py
   → refusal if the dense score is too low  src/linguadocs/api/routes_ask.py
   → prompt + local LLM (Ollama, SSE)       src/linguadocs/llm/
   → answer + clickable sources
```

The sharp edges, briefly:

- **Isolation** — the `user_id` from the JWT is added to **every** Qdrant query; without it, no search can run.
- **Reranker unavailable** — no silent fallback to score sorting: `/ask` answers **503** with an explicit message.
- **Refusal** — the `REFUSAL_THRESHOLD` applies to the dense score (k=3), not to the RRF score, which cannot tell out-of-domain queries apart.
- **Tools** — summary / quiz / flashcards / translation are wired to `mocks.py` until the LLM is connected.

---

## Coming soon

Four features are **mocked** (`mocks.py`): they simulate a delay so the interface loading states can be exercised. With the default `USE_MOCK_*=true`, each route answers `200` with `"status": "coming_soon"`; setting a flag to `false` makes that route answer `501` until the real LLM route exists.

- Document summary
- Quiz
- Flashcards
- Translation

---

## Evaluation

Offline retrieval evaluation on an aligned **UN parallel corpus** (EN · FR · ES · AR), using the same chunking and models as the app (`chunks_eval` collection, never the app's `chunks`). Full report: [`docs/results/E4_hybrid.md`](docs/results/E4_hybrid.md) · raw rows: [`docs/results/E4_hybrid.csv`](docs/results/E4_hybrid.csv).

### System Retrieval Performance Evaluation

An offline evaluation was conducted using three query sets: cross-lingual (96 queries), monolingual (100 queries), and exact identifier search (20 queries), covering four languages (FR, AR, EN, ES).

**Comparison of retrieval strategies:**

| Evaluation set | Dense (bge-m3) Hit@3 / Hit@5 | Hybrid RRF Hit@3 / Hit@5 |
|---|---:|---:|
| Cross-lingual | **41.7% / 56.2%** | 27.1% / 38.5% |
| Monolingual | 69% / 78% | **100% / 100%** |
| Exact identifiers | 75% / 75% | **95% / 95%** |

The results show that:

- **Cross-lingual retrieval:** The dense approach (bge-m3) performs better because it retrieves passages based on semantic similarity, even when the query and the document are written in different languages.
- **Monolingual retrieval and exact identifiers:** The hybrid approach (Dense + BM25 with RRF fusion) achieves better results by combining semantic search with lexical matching.

**Reranking evaluation:**

Reranking with `BAAI/bge-reranker-v2-m3` was tested on the hybrid cross-lingual pipeline. It improves Hit@3 from 27.1% to 41.7% (+14.6 percentage points) and Hit@5 from 38.5% to 52.1% (+13.6 percentage points).

The reranker improves the ranking of retrieved passages, but its performance remains limited to the candidates returned by the initial retrieval stage.

**Conclusion:** The results suggest adapting the retrieval strategy to the query type: dense retrieval for cross-lingual queries, and hybrid retrieval for same-language queries and exact identifier searches.

**Reproduce** — the raw UN files are not versioned; download `UNv1.0.testsets.tar.gz` from [the UN corpus page](https://www.un.org/dgacm/en/content/uncorpus/download), copy `UNv1.0.devset.{ar,en,es,fr}` to `eval/datasets/un/`, then:

```bash
uv run python eval/prepare_un.py
uv run python eval/run_hybrid.py --help
```
