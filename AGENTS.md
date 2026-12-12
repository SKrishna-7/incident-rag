# AGENTS.md — Postmortem & RFC Advanced RAG System

## Objective
Build a modular, framework-free Advanced RAG and decoupled evaluation engine over Engineering Incident Postmortems and IETF RFCs that systematically solves and benchmarks real-world retrieval bottlenecks.

## Tech Stack Boundaries

### Allowed Technologies (Strictly Enforced)
- **Language:** Python 3.11+
- **Package & Project Config:** `pyproject.toml` (compatible with `uv` or `pip`)
- **Data Validation & Config:** `pydantic` (v2) and `pydantic-settings`
- **Vector & Hybrid Search Store:** Local Qdrant via Docker (`qdrant/qdrant`) accessed strictly through `qdrant-client` using named `dense` and `sparse` (`Modifier.IDF`) vectors with `prefetch` + RRF fusion
- **Parent Chunk & Idempotency Store:** Standard library `sqlite3` (raw parameterized SQL only)
- **Local Embeddings, Sparse BM25 & Reranking:** `fastembed` (ONNX runtime / `fastembed-gpu`) for local dense embeddings (e.g., `BAAI/bge-small-en-v1.5` or `BAAI/bge-base-en-v1.5`), stateless sparse BM25 encoding (`Qdrant/bm25`), and local cross-encoder reranking (e.g., `Xenova/ms-marco-MiniLM-L-6-v2` or `BAAI/bge-reranker-base`)
- **Exact Tokenization:** `tiktoken` (`cl100k_base`) as a low-level utility library for deterministic chunk sizing and hard context-budget truncation
- **LLM Client:** Official `openai` Python SDK configured to support any OpenAI-compatible endpoint (Groq, Gemini OpenAI-compat, Ollama, or OpenAI) via environment variables, wrapped behind a single `LLMClient` Protocol
- **Async & HTTP:** Standard library `asyncio` and `httpx`
- **CLI & Thin API:** `typer` (CLI) and `fastapi` + `uvicorn` (minimal demo API in final phase only)
- **Testing & Linting:** `pytest`, `pytest-asyncio`, `ruff`

### Forbidden Technologies (Do NOT Introduce)
- **NO** RAG or evaluation orchestration frameworks: `langchain`, `langchain-community`, `llama-index`, `haystack`, `crewai`, `dspy`, `ragas`, `deepeval`
- **NO** NLP / BM25 bloat frameworks when FastEmbed handles sparse vectors: `rank-bm25`, `nltk`, `spacy`
- **NO** alternative vector stores: `chromadb`, `faiss`, `pinecone`, `weaviate`, `milvus`, `pgvector`
- **NO** heavy ORMs: `sqlalchemy`, `sqlmodel`, `tortoise-orm`
- **NO** heavy ML dependencies unless explicitly approved: do NOT install full `torch` or `sentence-transformers` while `fastembed` / `fastembed-gpu` ONNX handles embeddings, sparse BM25, and reranking
- **NO** premature production infra: Kubernetes manifests, Terraform, Kafka, Celery, Redis clusters, Prometheus/Grafana, or auth/RBAC layers
- **NO** modifications to `data/corpus/` or `data/raw/` (treat downloaded corpus files as strictly read-only)

## Directory Structure
```text
.
├── AGENTS.md
├── pyproject.toml
├── docker-compose.yml              # Single local Qdrant service only
├── .env.example
├── data/
│   └── corpus/                     # READ-ONLY pre-downloaded dataset
│       ├── manifest.jsonl
│       ├── postmortems/*.md
│       └── rfcs/rfc*.txt
├── src/
│   └── incident_rag/
│       ├── __init__.py
│       ├── config.py               # Pydantic Settings + ablation feature flags
│       ├── core/
│       │   ├── schemas.py          # Document, ParentChunk, ChildChunk, SearchResult, Trace, EvalRecord
│       │   ├── protocols.py        # Embedder, SparseEncoder, Reranker, VectorStore, ParentStore, LLMClient
│       │   └── tokens.py           # Exact tiktoken (cl100k_base) token counting and budget truncation
│       ├── storage/
│       │   ├── qdrant_store.py     # Named dense+sparse (Modifier.IDF) collection, metadata pre-filtering, RRF
│       │   └── sqlite_store.py     # Parent chunk hydration, doc content-hash tracking, semantic cache
│       ├── ingestion/
│       │   ├── parsers.py          # Type-aware parsers (Postmortem Markdown vs. RFC sections & ASCII diagrams)
│       │   ├── chunker.py          # Parent-child chunker + contextual header injection
│       │   ├── tokenizer.py        # Stateless FastEmbed Qdrant/bm25 sparse encoder
│       │   └── pipeline.py         # Idempotent SHA-256 ingestion orchestrator
│       ├── retrieval/
│       │   ├── query_analyzer.py   # Metadata filter extraction & comparative query decomposition
│       │   ├── reranker.py         # Local ONNX cross-encoder + calibrated Confidence Gate
│       │   └── pipeline.py         # Async hybrid retriever, quota merger, parent hydration
│       ├── generation/
│       │   ├── prompts.py          # Strict groundedness & inline [chunk_id] citation templates
│       │   ├── verifier.py         # Deterministic citation ID validator
│       │   └── pipeline.py         # Streaming generator, refusal short-circuit, per-stage JSON tracer
│       ├── evals/
│       │   ├── dataset.py          # Stratified golden_set.jsonl loader & schema validator
│       │   ├── tier1_metrics.py    # Deterministic Recall@20, MRR@5, NDCG@5, Gate Refusal, P95 Latency
│       │   ├── tier2_judge.py      # Async binary PASS/FAIL LLM-as-a-Judge (Faithfulness, Correctness)
│       │   └── runner.py           # V0-V4 ablation ladder executor & Markdown diff table generator
│       └── api/
│           ├── cli.py              # Typer CLI (ingest, query, eval)
│           └── server.py           # Minimal FastAPI streaming endpoint
├── evals/
│   └── golden_set.jsonl            # Stratified 60-80 query evaluation set
└── tests/
    ├── test_parsers.py
    ├── test_tokenizer.py
    ├── test_retrieval.py
    └── test_evals.py
```

## Execution Phases

- **Phase 0 — Onboarding & Corpus Audit (Read-Only):** Read `AGENTS.md`, inspect `data/corpus/manifest.jsonl` plus sample postmortem and RFC files, verify environment readiness, and present a concise architectural understanding & risk report. Write ZERO files.
- **Phase 1 — Foundation, Contracts & Infrastructure:** Create `pyproject.toml`, `docker-compose.yml`, `.env.example`, `config.py` (with explicit V0–V4 ablation flags), `core/schemas.py`, `core/protocols.py`, and empty module stubs matching the directory tree.
- **Phase 2 — Storage Layer & Type-Aware Ingestion:** Implement `storage/sqlite_store.py`, `storage/qdrant_store.py`, `ingestion/parsers.py`, `ingestion/chunker.py`, `ingestion/tokenizer.py`, and idempotent `ingestion/pipeline.py` with unit tests.
- **Phase 3 — Hybrid Retrieval, Reranking & Confidence Gate:** Implement `retrieval/query_analyzer.py`, `retrieval/reranker.py`, and `retrieval/pipeline.py` supporting V0 (dense-only) through V4 (hybrid + parent-child + rerank/gate + metadata filter + comparative decomposition).
- **Phase 4 — Grounded Generation, Citation Verifier & Tracing:** Implement `generation/prompts.py`, `generation/verifier.py`, and `generation/pipeline.py` with per-stage latency logging (`embed_ms`, `search_ms`, `rerank_ms`, `ttft_ms`).
- **Phase 5 — Decoupled Two-Tier Evaluation Engine:** Implement `evals/dataset.py`, `evals/tier1_metrics.py`, `evals/tier2_judge.py`, `evals/runner.py`, and author the initial stratified `evals/golden_set.jsonl` grounded strictly in the indexed corpus.
- **Phase 6 — Thin CLI & FastAPI Demo Surface:** Implement `api/cli.py` and `api/server.py` and run an end-to-end ablation diff check.

## Strict Coding Standards
1. **Dependency Injection Everywhere:** Every pipeline class must receive its dependencies (`VectorStore`, `ParentStore`, `Embedder`, `Reranker`, `LLMClient`) via constructor arguments typed against `core/protocols.py`. Never instantiate global clients inside modules.
2. **Complete Type Hints:** Every function, method, and class attribute must have strict Python 3.11+ type annotations (`list[str]`, `str | None`).
3. **Explicit Ablation Flags:** `config.py` must expose boolean toggles (`enable_hybrid`, `enable_contextual_headers`, `enable_parent_hydration`, `enable_reranker`, `enable_confidence_gate`, `enable_metadata_filter`, `enable_query_decomposition`) so V0–V4 run through the exact same code path.
4. **No Silent Fallbacks:** If Qdrant is unreachable, an env var is missing, or a parser encounters malformed input, raise a typed domain exception with context rather than silently returning empty lists.
5. **Deterministic Testing:** Unit tests must run completely offline using fake/in-memory implementations of `core/protocols.py` without requiring Docker or external LLM API keys.
6. **Observability Contract:** Every online query must return both the answer object and a structured `QueryTrace` capturing stage latencies, retrieved chunk IDs, reranker scores, and gate decisions.

## Interview-Ready Readability & Syntax Standards
1. **Simple, Linear Python Syntax:** Prefer clear, step-by-step statements and readable `for` loops over nested list/dict comprehensions, chained ternaries, `lambda` tricks, or metaprogramming.
2. **Flat Control Flow (Guard Clauses):** Use early returns to handle edge cases and errors at the top of a function. Avoid nesting `if`/`for` blocks more than 2 levels deep.
3. **Small, Single-Purpose Functions:** Keep functions focused on one clear job (target under ~35 lines). If a pipeline stage has multiple steps, break them into well-named private helper methods (`_compute_rrf_score`, `_apply_confidence_gate`) so the main `run()` method reads like a high-level whiteboard diagram.
4. **Interview-Friendly Naming:** Use full, descriptive domain names (`candidate_chunks`, `rerank_threshold`, `hydrated_parents`) instead of cryptic abbreviations (`res`, `tmp`, `x`, `d`).
5. **Short "Why" Docstrings & Comments:** Add a concise 1–2 line docstring on every public class and method explaining its architectural role. Add brief inline comments ONLY on non-obvious systems logic (e.g., why `k=60` in RRF, why underscores are preserved in BM25, why the gate short-circuits before the LLM). Never write noisy comments stating the obvious.
6. **Readable LLM Prompt Templates:** Write every LLM prompt as a clean triple-quoted multi-line string organized with clear headings (`### Role`, `### Rules`, `### Context`, `### Output Format`) and short bullet points—never as dense single-paragraph walls of text.
